"""Lead autopilot, fifth part — rolls out finished work by itself
(docs/TASKS-V2.md). Own switch, which needs the autopilot's, and only where
projects.yaml says ``autopilot: {release: true}``. With ``release: trial`` it
only notes what it would have done (``_look``), whatever the switches say.

No agent takes part and no route leads here: the web app looks once a minute
whether a task waits for nothing but its release stage and decides from what
it knows itself (``refusals``); what it cannot read counts as "no". Then that
task stays what it was before: the user's click. Who started the task makes no
difference, except that one that grew out of strangers' words never goes live
by itself. A finished task whose plan forgot the rollout gets the stage here
(``_forgotten``), if every check would let that release start.

One release at a time. The worker notes the images before and looks at the
services afterwards (worker/release_watch.py); unless all is well it puts the
old images back and the stage counts as failed (``db._release_gate``). Then the
switch goes off and the user is told. So nothing may be released here that old
images do not undo: ``LOCKED`` and ``LOCKED_LINES``.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Iterable, Optional

from .. import projects, triggers
from . import agent_roles, autoclose, click_rules, mirror, red_lines, sql_reads, stage_result
from . import db as tasks_db

log = logging.getLogger("agent_team.autorelease")

DAY_S = 24 * 3600.0
QUIET_S = 120.0       # the task chat may still be writing its summary
# Reasons that pass by themselves: the release still comes without the user.
APPLYING = "„Übernehmen“ läuft gerade"
WORKING = "im Task-Chat arbeitet gerade ein Agent"
FRESH_S = 3 * DAY_S   # older finished work that was never merged was left alone on purpose

_TEST = re.compile(r"(^|/)(tests?|__tests__|fixtures)/|(^|/)(test_[^/]*|conftest)\.py$|\.(test|spec)\.[a-z]+$", re.I)
_DOC = re.compile(r"\.(md|rst|txt)$", re.I)
_LEGAL = re.compile(r"datenschutz|impressum|nutzungsbeding|(^|[/_-])agb([/_.-]|$)|privacy|(^|[/_-])terms([/_.-]|$)", re.I)
# Changed files that stay the user's: (what the user reads, pattern).
LOCKED = (
    ("Einstellungen oder Infrastruktur", r"(^|/)(\.env[^/]*|(docker-)?compose[^/]*\.ya?ml|Dockerfile[^/]*|Caddyfile|nginx[^/]*|"
                                         r"crontab|\.github/.*|\.agents/.*|\.claude/(?!skills/|(CLAUDE|SESSION)\.md$).*)$"),
    ("neue oder andere Abhängigkeiten", r"(^|/)(requirements[^/]*\.(txt|in)|pyproject\.toml|poetry\.lock|uv\.lock|package(-lock)?\.json|"
                                        r"yarn\.lock|pnpm-lock\.yaml)$"),
    ("Datenbank-Schema", r"(^|/)(migrations?|alembic)/"),
    ("Anmeldung oder Zugriff", r"(^|[/_.-])((o?auth|authent|authori[sz])(?!or)\w*|log-?in|sessions?|passwor[dt]s?|secrets?|tokens?|credentials?|csrf|cors|admin|"
                               r"permissions?|security|konto|konten|accounts?)([/_.-]|$)"),
)
# Changed lines outside tests and docs.
ERASES = "Löschen von Daten"
LOCKED_LINES = (
    ("Datenbank-Schema", r"\b(ALTER|CREATE|DROP|RENAME)\s+(TABLE|UNIQUE\s+INDEX|INDEX|VIEW|MATERIALIZED|SCHEMA|TYPE|TRIGGER|FUNCTION)\b"
                         r"|SCHEMA_VERSION|\buser_version\b"),
    (ERASES, r"\bDELETE\s+FROM\b|\bTRUNCATE\b|\brmtree\b"),
)
# On a page or in a style sheet `truncate` is a class that cuts a text short.
_PAGE = re.compile(r"\.(css|scss|html?|j2|jinja2?|tsx|jsx|vue|svelte)$", re.I)

# A skill is a guide that agents read. What it may do by itself is a setting.
_SKILL = re.compile(r"^\.claude/skills/[^/]+/.", re.I)
_SKILL_RIGHTS = re.compile(r"""^[+-]\s*["']?(hooks|allowed-?tools|disallowed-?tools|permissions?|permission-?mode)["']?\s*:""", re.I)


# The user's words that this is not to go live yet.
_NOT_LIVE = re.compile(r"\b(nicht|kein(en)?|ohne)\s+(\w+\s+){0,2}(ausroll\w*|ausgerollt|deploy\w*|rollout|release|live|übernehmen|mergen)\b"
                       r"|\bnur\s+(\w+\s+){0,2}(branch|entwurf|konzept|analyse|studie|bericht)\b", re.I)
# The goal of a release stage the plan did not have. AUTO_RELEASE_RULES (worker/pipeline.py)
# allow only the services a goal names, so it names them by this rule.
GOAL = ("The plan of this task had no rollout, but its change is merged only now and not live yet. Find out which running "
        "services of this project contain or read the changed files (code, rules or config built into an image). Rebuild and "
        "recreate exactly those services, one after the other. Then run the data corrections that earlier stages prepared and "
        "tested for this task (see the deploy notes), after saving the old rows, and check every exit criterion live. If no "
        "running service uses the change, change nothing and say so. Steps that need more than this: `needs_input`.")


# What a release does to a service, in the planner's two languages; "after the
# restart, check that X is clean" does nothing to X.
_DOES = re.compile(r"\bre-?(build|creat|start|deploy)|\bdeploy|\broll(ing|ed)? ?out|\bstop|\bup -d\b|\bausroll|\bneu ?start"
                   r"|\bneu ?(bau|erstell|erzeug|gebaut|gestartet)|\bALTER SYSTEM\b", re.I)
_WHEN = re.compile(r"\b(after|before|since|until|nach|vor|seit|bis|beim)\s+((the|a|dem|den|einem|jedem)\s+)?"
                   r"(re-?start|deploy(ment)?|roll-?out|neustart)\b", re.I)
_LOOKS = re.compile(r"\b(check|verif|confirm|make sure|ensure|watch|compare|look (at|for|into)|query|prove|report|logs?\b|prüf|kontrollier"
                    r"|vergleich|beleg|bestätig|zeig)", re.I)


def available() -> bool:
    return projects.current().autopilot_release


def _click_services(task_id: int, goal: str) -> str:
    """What keeps this release with the user because of the services that the
    project leaves to them (``autopilot.click_services``), "" = nothing. The
    goal may name them in a list or a sentence of its own, so in a goal that
    restarts something only the parts that look at a service do not count. And
    the worker has a release renew every service that contains the change,
    named or not: which these are the final review notes in the task's state."""
    mine = projects.current().autopilot_click_services
    if not mine:
        return ""
    names, parts = re.compile("|".join(map(re.escape, mine)), re.I), re.split(r"[.;]\s+|\n", goal or "")
    does = [bool(_DOES.search(_WHEN.sub(" ", s))) for s in parts]
    text = [s for s, d in zip(parts, does) if any(does) and (d or not _LOOKS.search(names.sub(" ", s)))]
    seen = (mirror.worktree_state(task_id) or {}).get("services")
    if hit := [n for n in mine if n.lower() in "\n".join([*text, *map(str, seen or [])]).lower()]:
        return f"startet Dienste neu, die nur du freigibst: {', '.join(hit)}"
    return "" if isinstance(seen, list) else "unbekannt, welche Dienste die Änderung enthalten"


def load() -> bool:
    cfg = autoclose.load_config()
    return cfg["on"] and cfg["release"] and available()


def _open(rows: list[dict]) -> list[dict]:
    """"releasing" records without an outcome."""
    out: dict[int, dict] = {}
    for r in rows:
        if r.get("event") == "releasing":
            out[r["task"]] = r
        elif r.get("event") in ("released", "release_failed", "release_held"):
            out.pop(r.get("task"), None)
    return list(out.values())


def running(task_id: int) -> bool:
    return any(r["task"] == task_id for r in _open(autoclose.audit()))


def _waiting(task: dict, stages: list[dict]) -> Optional[dict]:
    """The release stage, when the task waits for nothing else."""
    pending = [s for s in stages if s["status"] == "pending"]
    if (task["status"] != "plan_ready" or task.get("origin") == tasks_db.OUTSIDE or len(pending) != 1
            or pending[0]["role"] not in agent_roles.CONFIRM_ROLES):
        return None
    return pending[0]


def _second_try(before: list[dict]) -> bool:
    """One release of this task failed, the autopilot had started it (so it had
    passed every check here), the old state is back, and a gate passed since."""
    tried = [s for s in before if s["role"] in agent_roles.CONFIRM_ROLES and s["status"] != "skipped"]
    return (len(tried) == 1 and tried[0].get("released_by") == stage_result.BY_AUTOPILOT
            and tried[0]["status"] == "done" and tried[0].get("verdict") == "fail" and stage_result.put_back(tried[0])
            and any(s["role"] in agent_roles.GATE_ROLES and s["status"] == "done" and s.get("verdict") == "pass"
                    and s["seq"] > tried[0]["seq"] for s in before))


def _only_guides(task_id: int) -> set[str]:
    """Repos in which the task changed nothing but skills: no suite tests them."""
    try:
        diff = (projects.current().control_dir / "worktrees" / f"{int(task_id)}.diff").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return set()
    paths: dict[str, list[str]] = {}
    repo = ""
    for line in diff.splitlines():
        if line.startswith("##### "):
            repo = line[6:].rsplit(" (", 1)[0]
        elif line.startswith("diff --git "):
            m = re.fullmatch(r"diff --git a/(.+) b/(.+)", line)
            paths.setdefault(repo, []).extend(m.groups() if m else ("?",))
    return {r for r, found in paths.items() if all(_SKILL.search(p) for p in found)}


def _confirmed(task: dict) -> set[str]:
    """The red lines for which somebody looked at exactly what is on the branch
    now: the adviser at its legal texts, the checker at what it deletes."""
    plan = task.get("plan") or {}
    now = {"legal": (plan.get("wording_ok"), click_rules.wording_in_task), "erase": (plan.get("erase_ok"), click_rules.change_in_task)}
    return {line for line, (ok, of_task) in now.items() if ok and ok != click_rules.PLANNED and ok == of_task(task["id"])}


def _click_refusals(task_id: int, state: dict, repos: set[str], confirmed: set[str]) -> list[str]:
    """What only the user lets through by the project's own rules, and new
    internet addresses (click_rules.py). ``confirmed``: _confirmed; there is
    no other legal rule in the change when "legal" is in it."""
    try:
        diff = (projects.current().control_dir / "worktrees" / f"{int(task_id)}.diff").read_text(encoding="utf-8")
        hits = click_rules.found(diff, {"repos": {n: state["repos"][n] for n in repos}})
    except (OSError, ValueError, TypeError) as e:
        log.warning("release of #%s: click rules not checked: %s", task_id, e)
        return ["nicht geprüft, ob neue Internet-Adressen oder etwas Rechtliches in der Änderung steckt"]
    return [f"enthält: {h}" for h in hits if h.line not in confirmed]


def _diff_refusals(task_id: int, repos: set[str], confirmed: set[str]) -> list[str]:
    try:
        diff = (projects.current().control_dir / "worktrees" / f"{int(task_id)}.diff").read_text(encoding="utf-8")
        texts = click_rules.legal_texts(diff) if "legal" in confirmed else set()
    except (OSError, ValueError):
        return ["Änderungen nicht lesbar"]
    if click_rules.CUT in diff[-100:]:
        return ["zu viele Änderungen, um sie ganz zu prüfen"]
    seen, hits, name, head = set(), {}, None, True
    sql: dict[str, list[str]] = {}      # text of .sql files; whole only of the new ones
    new: set[str] = set()
    for line in diff.splitlines():
        if line.startswith("##### "):
            seen.add(line[6:].rsplit(" (", 1)[0])
            name, head = None, True
        elif line.startswith("diff --git "):
            m = re.fullmatch(r"diff --git a/(.+) b/(.+)", line)
            if not m:       # quoted: a name with special characters
                return ["Änderungen nicht lesbar"]
            name, head = m.group(2), True
            for path in m.groups():
                if _TEST.search(path):
                    continue
                if path.lower().endswith(".sql"):
                    sql.setdefault(path, [])
                if _LEGAL.search(path) and path not in texts:
                    hits.setdefault("Rechtstexte", path)
                for what, rx in LOCKED:
                    if not _DOC.search(path) or what in ("Einstellungen oder Infrastruktur", "neue oder andere Abhängigkeiten"):
                        if re.search(rx, path, re.I):
                            hits.setdefault(what, path)
        elif head and name in sql and line.startswith("new file mode "):
            new.add(name)
        elif line.startswith("@@"):
            head = False
        elif name and not head and _SKILL.search(name) and _SKILL_RIGHTS.search(line):
            hits.setdefault(LOCKED[0][0], name)
        elif name in sql and not head and line[:1] != "+" and not line.startswith("\\ No newline"):
            new.discard(name)       # not only added lines, or one cut in two by an odd line break
        elif name and not head and line[:1] in "+-" and line and not _TEST.search(name) and not _DOC.search(name):
            if name in sql:
                sql[name].append(line[1:])
            line = line.replace("truncate", "") if _PAGE.search(name) else line
            for what, rx in LOCKED_LINES:
                if re.search(rx, line, re.I) and not (what == ERASES and "erase" in confirmed and not re.search(r"\bTRUNCATE\b", line, re.I)):
                    hits.setdefault(what, name)
    for path, lines in sql.items():
        text, own = "\n".join(lines), re.search(rf"(^|/)task-?{int(task_id)}/[^/]+$", path, re.I)
        if path not in new or not (sql_reads.only_reads(text) or own and sql_reads.puts_rows_back(text)):
            hits.setdefault("Datenbank-Schema", path)
    if seen != repos:
        return ["Änderungen nicht vollständig lesbar"]
    return [f"ändert {what} ({path})" for what, path in hits.items()]


def _branch_refusals(task_id: int, again: bool = False, confirmed: Iterable[str] = ()) -> list[str]:
    """``again``: the change may be merged already, by the release that failed."""
    st = mirror.worktree_state(task_id) or {}
    repos = st.get("repos")
    if not isinstance(repos, dict) or not repos or any(not isinstance(r, dict) or r.get("error") for r in repos.values()):
        return ["Stand des Task-Branches unbekannt"]
    if any(r.get("unsaved") for r in repos.values()):
        return ["nicht gespeicherte Änderungen im Arbeitsordner"]
    if (triggers.web_dir(projects.current()) / "worktrees" / f"{task_id}.apply").exists() or mirror.apply_step(task_id):
        return [APPLYING]
    changed = {n for n, r in repos.items() if r.get("ahead")}
    if not changed:
        return [] if again and st.get("applied") and st.get("pending") is False else ["keine Änderung im Task-Branch"]
    out = []
    tests = (st.get("suites_evidence") or {}).get("repos") or {}
    guides = _only_guides(task_id)
    if red := sorted(n for n in changed - guides if (tests.get(n) or {}).get("ok") is not True):
        out.append("kein grüner Testlauf für " + ", ".join(red))
    known = {n: agent_roles.current().normalise_repo(n) for n in changed - guides}
    if None in known.values():
        out.append("betroffene Repos unbekannt")
    click, unknown = agent_roles.current().click_repos()
    if hit := sorted((click | agent_roles.LIVE_BOT_REPOS) & set(known.values())):
        out.append(f"Repo nur mit deinem Klick: {', '.join(hit)}")
    if unknown:
        out.append("autopilot.click_repos nennt unbekannte Repos")
    return out + _diff_refusals(task_id, changed, {*confirmed}) + _click_refusals(task_id, st, changed, {*confirmed})


def _chat_refusals(task_id: int, since: Optional[float], now: float) -> list[str]:
    from ..chat import log as chatlog  # late: the chat package imports this one's
    channel = projects.task_channel_id(projects.current().id, task_id)
    if chatlog.archived(channel):
        return ["Task-Chat ist archiviert"]
    events = list(chatlog.iter_tail(channel))
    if not events or since is None:
        return ["Task-Chat nicht lesbar"]
    out = []
    if chatlog.open_requests(channel):
        out.append("offene Frage im Task-Chat")
    if autoclose.working(events):
        out.append(WORKING)
    if any(e.get("type") == "user" and (autoclose._when(e.get("ts")) or now) > since for e in events):
        out.append("du hast nach der letzten Stufe noch etwas geschrieben")
    return out


STEP_FIRST = "einen Schritt musst du vor dem Rollout selbst machen"


def refusals(task: dict, stages: list[dict], now: Optional[float] = None) -> list[str]:
    """Why this release stays the user's click ([] = may start)."""
    now = time.time() if now is None else now
    stage = _waiting(task, stages)
    if stage is None:
        return ["der Task wartet nicht nur auf den Rollout"]
    out = []
    if not task.get("self_started"):
        if (task.get("autopilot") or "off") == "off":
            out.append("du gibst bei diesem Task jede Stufe selbst frei")
        if _NOT_LIVE.search(" ".join(str(task.get(k) or "") for k in ("title", "details", "refined_spec"))):
            out.append("im Auftrag steht etwas gegen den Rollout")
    before = [s for s in stages if s["seq"] < stage["seq"]]
    if (own := projects.current().autopilot_release_roles) and stage["role"] not in own:
        out.append(f"die Rolle {mirror._role_label(stage['role'])} startest nur du")
    if kept := _click_services(task["id"], stage.get("goal") or ""):
        out.append(kept)
    if stage["attempt"]:
        out.append("der Rollout wurde schon einmal versucht")
    again = _second_try(before)
    if not again and any(s["role"] in agent_roles.CONFIRM_ROLES and s["status"] != "skipped" for s in before):
        out.append("der Task hatte schon einen Rollout")
    ran = [s for s in before if s["status"] != "skipped"]
    if not ran or any(s["status"] != "done" for s in ran):
        out.append("nicht alle Stufen davor sind fertig")
    gates = [s for s in ran if s["role"] in agent_roles.GATE_ROLES]
    if not gates or gates[-1].get("verdict") != "pass" or ran[-1].get("verdict") != "pass":
        out.append("die letzte Prüfung ist nicht bestanden")
    last = max((s["seq"] for s in gates), default=0)
    # ``by_release`` in the last gate's own words: this very release corrects it (db._release_gate asks for proof).
    if any(isinstance(f, dict) and not f.get("resolved") and not f.get("by_release") and str(f.get("severity") or "").lower() in ("high", "critical")
           for s in ran if s["seq"] >= last for f in s.get("findings") or []):
        out.append("offene schwere Befunde")
    # Of any stage: a later check that does not repeat it has not done the user's step.
    elif any(f.get("severity") == "high" for f in stage_result.user_findings(before)):
        out.append(STEP_FIRST)
    touches = (task.get("plan") or {}).get("touches")
    if not isinstance(touches, list) or any(t not in red_lines.TOUCHES for t in touches):
        out.append("der Plan sagt nicht klar, was er berührt")
        touches = []
    confirmed = _confirmed(task)
    if hit := ((set(touches) - set(projects.current().autopilot_allow)) | red_lines.words(task["title"], paper=autoclose.only_paper(task))) - confirmed:
        out.append("betrifft: " + ", ".join(sorted(red_lines.TOUCHES[t] for t in hit)))
    if "legal" not in confirmed and (adviser := click_rules.advisor()) and any(s["role"] == adviser for s in ran):
        out.append(f"{mirror._role_label(adviser)} war beteiligt")
    if task.get("paused_reason") or task.get("user_paused_at"):
        out.append("pausiert")
    out += _branch_refusals(task["id"], again, confirmed)
    out += _chat_refusals(task["id"], max((autoclose._when(s.get("finished_at")) or 0 for s in ran), default=None), now)
    return out


def _today(rows: list[dict], now: float) -> int:
    """The releases of the last 24 hours. One that was put off has changed nothing."""
    recent = [r.get("event") for r in rows if now - float(r.get("ts") or 0) < DAY_S]
    return max(0, recent.count("releasing") - recent.count("release_held"))


def _day_full(rows: list[dict], now: float) -> bool:
    return _today(rows, now) >= projects.current().autopilot_max_per_day


def pending(task: dict, stages: list[dict], now: Optional[float] = None) -> bool:
    """The autopilot will roll this out by itself: no card, no push for the
    user. Asked anew each time, so a reason that turns up brings them back."""
    try:
        now = time.time() if now is None else now
        return (_waiting(task, stages) is not None and load() and not _day_full(autoclose.audit(), now)
                and not set(refusals(task, stages, now)) - {APPLYING, WORKING})
    except Exception:  # noqa: BLE001 — in doubt the user is asked
        log.exception("release of #%s: cannot tell who starts it", task.get("id"))
        return False


def why_user(task: dict, stages: list[dict], now: Optional[float] = None) -> str:
    """For the card: why a release that the autopilot could do stays the
    user's click; "" where that is no question (switched off, not waiting for it)."""
    try:
        now = time.time() if now is None else now
        if _waiting(task, stages) is None or not load():
            return ""
        full = [f"schon {projects.current().autopilot_max_per_day} Rollouts in 24 Stunden"] if _day_full(autoclose.audit(), now) else []
        return "; ".join([*refusals(task, stages, now), *full])
    except Exception:  # noqa: BLE001 — only the explanation is missing
        log.exception("release of #%s: no reason for the card", task.get("id"))
        return ""


def _limit(rows: list[dict], now: float) -> str:
    if _day_full(rows, now):
        return f"schon {projects.current().autopilot_max_per_day} Rollouts in 24 Stunden"
    if (r := tasks_db.release_open()) is not None:
        return f"der Rollout von #{r['task']} ist noch nicht fertig"
    ok, why = tasks_db.budget_gate()
    return "" if ok else f"Budget: {why}"


def held(task: dict) -> str:
    """The stopped release in the same repo that this one waits for ("" = none)."""
    r = tasks_db.release_open(task.get("repos") or [])
    if r is None:
        return ""
    return f"der Rollout von #{r['task']} " + (
        "wartet auf deine Antwort" if r["asks"] else f"macht erst am {datetime.fromisoformat(r['until']):%d.%m. um %H:%M} weiter"
        if r["until"] else "ist noch nicht fertig")


def _goto(task_id: int) -> list[list[dict]]:
    return [[{"label": "Zum Task", "data": f"goto:{task_id}"}]]


def _settle(lead: str) -> None:
    """What became of the releases started here."""
    for r in _open(autoclose.audit()):
        tid = r["task"]
        task = tasks_db.get_task(tid)
        s = next((s for s in tasks_db.list_stages(tid) if s["seq"] == r["seq"]), None) if task else None
        if s is None or (s["status"] not in ("done", "failed", "skipped") and task["status"] not in ("closed", "backlog")):
            continue
        title = f"#{tid} {task['title']}" if task else f"#{tid}"
        if s["status"] == "done" and s["verdict"] == "pass":
            autoclose.record("released", task=tid, title=task["title"])
            due = autoclose.proof_due(tasks_db.list_stages(tid))
            later = (f" Der Nachweis, dass es wirkt, ist erst ab {due:%d.%m. %H:%M} möglich; bis dahin bleibt der Task offen."
                     if due else "")
            mirror._post(lead, "alert", {"title": f"Selbst ausgerollt: {title}"[:200], "source": "autopilot", "level": "info",
                                         "text": f"{s['summary'] or 'Die Release-Stufe ist bestanden.'}\n\nDanach geprüft: "
                                                 f"Alle Dienste laufen.{later}", "buttons": _goto(tid)})
            continue
        if s["status"] == "skipped" and (s["summary"] or "").startswith(stage_result.MERGED_ANEW):
            autoclose.record("release_held", task=tid, title=task["title"])
            mirror._post(lead, "alert", {"title": f"Rollout verschoben: {title}"[:200], "source": "autopilot", "level": "info",
                                         "text": f"{s['summary']}\n\nDas prüft jetzt der {mirror._role_label(agent_roles.FINAL.role)} noch "
                                                 "einmal. Danach entscheidet der Autopilot neu; du musst nichts tun.", "buttons": _goto(tid)})
            continue
        why = (s["summary"] if s["status"] == "done" else s["error"]) or "ohne Angabe"
        early = s["status"] == "failed" and why.startswith(stage_result.NOTHING_YET)
        autoclose.record("release_failed", task=tid, title=task["title"], error=why[:300])
        if not early and autoclose.load_config()["release"]:
            autoclose.set_release(False, f"aus, weil der Rollout von #{tid} nicht geklappt hat")
        rest = ("Diesen Rollout startet er nicht noch einmal, er wartet auf dich." if early else
                "Selbst ausrollen ist jetzt aus, bis du es wieder einschaltest.")
        mirror._post(lead, "alert", {"title": f"Rollout nicht geklappt: {title}"[:200], "source": "autopilot",
                                     "level": "important", "text": f"{why[:2500]}\n\n{rest}", "buttons": _goto(tid)})


def _look(now: float) -> None:
    """Notes for every waiting release what the checks say, once per answer: in a
    project where this is only on trial (``release: trial``) nothing else happens,
    elsewhere it shows in the weekly report what keeps the releases with the user."""
    if not (projects.current().autopilot_trial or load()):
        return
    last = {(r["task"], r["seq"]): r["reasons"] for r in autoclose.audit() if r.get("event") == "looked"}
    for row in tasks_db.list_tasks():
        if row["status"] != "plan_ready":
            continue
        task, stages = tasks_db.get_task(row["id"]), tasks_db.list_stages(row["id"])
        stage, changed = _waiting(task, stages) if task else None, autoclose._when((task or {}).get("updated_at"))
        if stage is None or changed is None or now - changed < QUIET_S:
            continue
        why = refusals(task, stages, now)
        if not {APPLYING, WORKING} & set(why) and last.get((task["id"], stage["seq"])) != why:
            autoclose.record("looked", task=task["id"], title=task["title"], seq=stage["seq"], reasons=why)


def looked(since: float = 0.0, rows: Optional[list[dict]] = None) -> list[dict]:
    """What the checks last said about each release, and how it ended (``ok``,
    None = not yet or never): of a trial this is the result."""
    last = {(r["task"], r["seq"]): r for r in (autoclose.audit() if rows is None else rows) if r.get("event") == "looked"}
    out = []
    for (tid, seq), r in sorted(last.items(), key=lambda x: -x[1]["ts"])[:200]:
        s = next((s for s in tasks_db.list_stages(tid) if s["seq"] == seq), None)
        if s is None or s["role"] not in agent_roles.CONFIRM_ROLES:     # planned anew: another stage has its number
            continue
        done = s["status"] in ("done", "failed")
        if max(float(r["ts"]), (autoclose._when(s.get("finished_at")) or 0.0) if done else 0.0) >= since:
            out.append({"ts": r["ts"], "task": tid, "title": r["title"], "reasons": r["reasons"],
                        "itself": s["released_by"] == stage_result.BY_AUTOPILOT,
                        "ok": (s["status"] == "done" and s["verdict"] == "pass") if done else None})
    return sorted(out, key=lambda r: -r["ts"])


def trial(rows: list[dict]) -> Optional[dict]:
    """For the lead chat, where releases are only on trial."""
    if not projects.current().autopilot_trial:
        return None
    seen = looked(rows=rows)
    would = [r for r in seen if not r["reasons"]]
    return {"would": len(would), "good": sum(r["ok"] is True for r in would), "bad": sum(r["ok"] is False for r in would),
            "left": len(seen) - len(would), "log": seen[:12]}


def tick(now: Optional[float] = None) -> Optional[int]:
    """One round for the current project: at most one release starts."""
    now = time.time() if now is None else now
    lead = projects.lead_channel(projects.current().id)
    if lead is None:
        return None
    _settle(lead.id)
    _look(now)
    if not load() or _limit(autoclose.audit(), now):
        return None
    for row in tasks_db.list_tasks():
        if row["status"] != "plan_ready":
            continue
        tid = row["id"]
        task, stages = tasks_db.get_task(tid), tasks_db.list_stages(tid)
        changed = autoclose._when((task or {}).get("updated_at"))
        if not task or changed is None or now - changed < QUIET_S or refusals(task, stages, now) or held(task):
            continue
        seq = _waiting(task, stages)["seq"]
        confirmed = _confirmed(task)
        said = [f"Rechtstexte sind geändert, aber nur {'zugunsten der Nutzer' if task['plan']['favour'] else 'im Wortlaut'}. "
                f"{mirror._opinion(stages)}"] if "legal" in confirmed else []
        if "erase" in confirmed and red_lines.erases(task["plan"]):
            said.append(f"Es ändert sich, was die App künftig löscht. {mirror._opinion(stages, tasks_db.is_checker)}")
        # The record first: nothing goes live that the lead chat does not show.
        if not mirror._post(lead.id, "alert", {
                "title": f"Rollt selbst aus: #{tid} {task['title']}"[:200], "source": "autopilot", "level": "info",
                "text": "Alle Stufen sind bestanden, die Tests sind grün, keine rote Linie ist berührt. Danach wird geprüft, "
                        "ob alle Dienste laufen. Wenn nicht, kommt der alte Stand zurück, und du bekommst eine Meldung."
                        + "".join(f"\n\n{x}" for x in said),
                "buttons": _goto(tid)}):
            return None
        autoclose.record("releasing", task=tid, title=task["title"], seq=seq)
        # Posting took a moment: look again before anything goes live.
        fresh = tasks_db.get_task(tid)
        if (fresh and load() and not refusals(fresh, tasks_db.list_stages(tid))
                and tasks_db.start_release(tid, seq, task["updated_at"]) is not None):
            return tid
        autoclose.record("release_failed", task=tid, title=task["title"], error="der Task hat sich gerade geändert")
        mirror._post(lead.id, "alert", {"title": f"Doch nicht ausgerollt: #{tid} {task['title']}"[:200], "source": "autopilot",
                                        "level": "info", "text": "Der Task hat sich im selben Moment geändert.", "buttons": _goto(tid)})
        return None
    for row in tasks_db.recent_done(int(FRESH_S / DAY_S)):
        _add_forgotten(row["id"], now)
    return None


def _forgotten(task: dict, stages: list[dict], now: float) -> Optional[dict]:
    """The release stage that this finished task lacks, when nothing but its
    absence keeps the work from going live."""
    changed = autoclose._when(task.get("updated_at"))
    roles = agent_roles.CONFIRM_ROLES & set(agent_roles.FINAL_MAY_FOLLOW)
    roles &= set(projects.current().autopilot_release_roles) or roles
    if (task["status"] != "done" or task.get("mode") != "pipeline" or changed is None
            or not QUIET_S <= now - changed < FRESH_S or not stages or len(roles) != 1
            or any(s["role"] in agent_roles.CONFIRM_ROLES for s in stages)     # also one the user skipped
            or _NOT_LIVE.search(" ".join(str(task.get(k) or "") for k in ("title", "details", "refined_spec")))):
        return None
    stage = {"seq": max(s["seq"] for s in stages) + 1, "role": next(iter(roles)), "status": "pending", "attempt": 0}
    return None if refusals({**task, "status": "plan_ready"}, [*stages, stage], now) else stage


def _add_forgotten(task_id: int, now: float) -> None:
    """The next rounds then release it like any other."""
    task, stages = tasks_db.get_task(task_id), tasks_db.list_stages(task_id)
    if (task and (stage := _forgotten(task, stages, now))
            and tasks_db.add_release(task_id, stage["seq"], stage["role"], GOAL, task["updated_at"])):
        autoclose.record("release_added", task=task_id, title=task["title"], seq=stage["seq"])


def status(cfg: dict, rows: list[dict]) -> Optional[dict]:
    """None where the project does not allow it. ``waiting``: what waits for
    the user's tap all the same, and why."""
    if not available():
        return None
    now, waiting = time.time(), []
    for row in tasks_db.list_tasks():
        if row["status"] != "plan_ready":
            continue
        task, stages = tasks_db.get_task(row["id"]), tasks_db.list_stages(row["id"])
        if task and _waiting(task, stages):
            waiting.append({"task": row["id"], "title": row["title"], "reasons": refusals(task, stages, now), "hold": held(task)})
    return {"on": cfg["on"] and cfg["release"], "note": cfg["release_note"], "today": _today(rows, now),
            "per_day": projects.current().autopilot_max_per_day, "hold": _limit(rows, now), "waiting": waiting}
