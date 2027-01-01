"""Lead autopilot — closes finished tasks by itself (docs/TASKS-V2.md).

Closing means one thing only: the chat of a task that is already ``done`` is
archived, like the user's tap on "Abschließen". Nothing is started, merged,
deployed, answered or deleted, and "Wieder öffnen" undoes it.

The lead run only nominates (``POST …/tasks/<id>/autoclose``). Every agent on
the internal network could call that route, so nothing depends on who calls:
``refusals`` decides from what the web app knows itself, and what it cannot
read counts as "no". Two accounts have to say that nothing is open — the task
chat's (the lists saved with its summary) and the lead's. A point for later
("check_later", "leftover", a medium finding) may instead have a follow-up
task: the lead names point and task, ``covered`` checks that the task exists.
Or the lead saw that it is settled since and says what it saw (``proven``).
A "decision" never can. The other half of the autopilot is ``retests.py``.

Switched off (default) the same checks run and are recorded, so the lead's
card can say "Autopilot hätte abgeschlossen" (the trial, ``status``).

State lives in ``<data>/autopilot/<project>/``, which only the web app can
write (the chat service has data/ read-only, workers do not mount it):
``config.json`` (switch, tasks the user reopened) and ``audit.jsonl``
(append-only; the messages in the lead channel are only its display).
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from .. import projects, triggers
from . import agent_roles, mirror, stage_result
from . import db as tasks_db

QUIET_S = 3600.0        # nothing happened in the task chat for this long
PROOF_MIN = 20          # "erledigt" alone is no proof
MAX_CLOSES = 5          # per CAP_WINDOW_S (= one lead run)
CAP_WINDOW_S = 3600.0
TRIAL_CASES = 30        # "would have closed" cases before switching on is advised

# What may still be open, as separate lists: one free text let "can stay as it
# is" hide a decision that was the user's.
OPEN_FIELDS = {"decision": "Entscheidung für dich", "check_later": "später prüfen",
               "leftover": "Rest ohne Task"}

# Findings of these severities are still open work. Stages store "med"
# (stage_result), the test gates "medium" (tasks/db.py).
OPEN_SEVERITIES = ("med", "medium", "high", "critical")

_lock = threading.Lock()


def root(project: Optional[projects.Project] = None) -> Path:
    return projects.DATA_ROOT / "autopilot" / (project or projects.current()).id


# ---- switch and audit ------------------------------------------------------------

_OFF = {"on": False, "note": "", "reopened": [], "start": False, "start_note": "", "release": False, "release_note": ""}


def load_config() -> dict:
    """The switches with their notes and what the user reopened; missing or unreadable = off."""
    try:
        raw = json.loads((root() / "config.json").read_text(encoding="utf-8"))
        return {"on": raw["on"] is True, "note": str(raw.get("note") or ""),
                "reopened": [int(x) for x in raw.get("reopened") or []],
                "start": raw.get("start") is True, "start_note": str(raw.get("start_note") or ""),
                "release": raw.get("release") is True, "release_note": str(raw.get("release_note") or "")}
    except FileNotFoundError:
        return dict(_OFF)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {**_OFF, "note": "Einstellung nicht lesbar"}


def _save_config(cfg: dict) -> None:
    path = root() / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def set_on(on: bool, note: str = "") -> dict:
    with _lock:
        cfg = {**load_config(), "on": bool(on), "note": note}
        if not on:
            cfg.update(start=False, start_note="", release=False, release_note="")   # switched on again on its own only
        _save_config(cfg)
    record("switch", on=bool(on), note=note)
    return cfg


def set_start(on: bool, note: str = "") -> bool:
    """The switch of autostart.py. False = refused, the autopilot itself is off."""
    with _lock:
        cfg = load_config()
        if on and not cfg["on"]:
            return False
        _save_config({**cfg, "start": bool(on), "start_note": note})
    record("start_switch", on=bool(on), note=note)
    return True


def set_release(on: bool, note: str = "") -> bool:
    """The switch of autorelease.py. False = refused: the autopilot is off, or
    the project does not allow it."""
    from . import autorelease  # late: it builds on this module
    with _lock:
        cfg = load_config()
        if on and not (cfg["on"] and autorelease.available()):
            return False
        _save_config({**cfg, "release": bool(on), "release_note": note})
    record("release_switch", on=bool(on), note=note)
    return True


def record(event: str, **data: Any) -> None:
    path = root() / "audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {"ts": time.time(), "event": event, **data}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


def audit() -> list[dict]:
    try:
        raw = (root() / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in raw:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def closed_by_autopilot(task_id: int) -> bool:
    """Its last word on the task is that it closed it. "closing" without
    "failed" counts: the marker may be set and only the last line missing."""
    last = next((r for r in reversed(audit()) if r.get("task") == task_id
                 and r.get("event") in ("closing", "closed", "failed", "reopened")), None)
    return bool(last) and last["event"] in ("closing", "closed")


def reopened(task_id: int) -> bool:
    """The user brought a task back that the autopilot had closed: it stays
    away from that task for good and is off until the user switches it on.
    In the trial it is an objection to what it would have done."""
    rows = [r for r in audit() if r.get("task") == task_id]
    if any(r.get("event") == "would_close" for r in rows) and not any(r.get("event") == "objection" for r in rows):
        record("objection", task=task_id)
    if not closed_by_autopilot(task_id):
        return False
    with _lock:
        cfg = load_config()
        _save_config({**_OFF, "note": f"aus, weil du #{task_id} wieder geöffnet hast",
                      "reopened": sorted({*cfg["reopened"], task_id})})
    record("reopened", task=task_id)
    return True


# ---- the checks --------------------------------------------------------------------

def _when(value: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def open_points(fields: Any) -> Optional[list[str]]:
    """What the lists name, or None unless all three are really there."""
    if not isinstance(fields, dict):
        return None
    out = []
    for key, label in OPEN_FIELDS.items():
        rows = fields.get(key)
        if not isinstance(rows, list) or not all(isinstance(x, str) for x in rows):
            return None
        out += [f"{label}: {x.strip()}" for x in rows if x.strip()]
    return out


def _norm(point: Any) -> str:
    return " ".join(str(point or "").split())


def covered(task_id: int, claims: Iterable[dict]) -> dict[str, dict]:
    """point -> the task that takes care of it, for the lead's claims
    ({point, task}) whose task is really there and still to be done (a finished or dropped
    one will not look at the point any more)."""
    out = {}
    for c in claims:
        t = tasks_db.get_task(int(c["task"])) if _norm(c.get("point")) else None
        if t and t["id"] != task_id and t["status"] not in ("closed", "done"):
            out[_norm(c["point"])] = t
    return out


def proven(claims: Iterable[dict]) -> dict[str, str]:
    """point -> what the lead saw, for points it found settled since
    ({point, proof}). A look on a day still to come cannot be over yet."""
    from . import autostart  # late: it builds on this module
    return {_norm(c.get("point")): _norm(c.get("proof")) for c in claims
            if _norm(c.get("point")) and len(_norm(c.get("proof"))) >= PROOF_MIN and not autostart._dated(_norm(c["point"]))}


def corrected(stages: list[dict]) -> set[str]:
    """Ids of ``by_release`` findings that a passed release stage reports as gone."""
    owed: set[str] = set()
    out: set[str] = set()
    for s in sorted((s for s in stages if s["status"] == "done"), key=lambda s: s["seq"]):
        release = s["role"] in agent_roles.CONFIRM_ROLES and s.get("verdict") == "pass"
        for f in s.get("findings") or []:
            if not isinstance(f, dict):
                continue
            if f.get("resolved"):
                if release and f.get("id") in owed:
                    out.add(f["id"])
            else:
                out.discard(f.get("id"))
                (owed.add if f.get("by_release") or release and f.get("proof_from") else owed.discard)(f.get("id"))
    return out


def unproven(stages: list[dict]) -> dict[str, tuple[int, datetime]]:
    """id -> (stage, when it can be looked at) for what a passed release could not show yet."""
    out: dict[str, tuple[int, datetime]] = {}
    for s in sorted((s for s in stages if s["status"] == "done"), key=lambda s: s["seq"]):
        for f in s.get("findings") or []:
            if not isinstance(f, dict) or not f.get("id"):
                continue
            when = stage_result.proof_from(f)
            if when and s["role"] in agent_roles.CONFIRM_ROLES and s.get("verdict") == "pass":
                out[f["id"]] = (s["seq"], when)
            elif f.get("resolved"):
                out.pop(f["id"], None)
    return out


def proof_due(stages: list[dict]) -> Optional[datetime]:
    """When everything that is still to be shown can be looked at; None = nothing is."""
    return max((when for _, when in unproven(stages).values()), default=None)


def open_findings(stages: list[dict]) -> list[tuple[dict, dict]]:
    """(stage, finding) that somebody still has to look at. Whatever its
    severity, one without its proof counts, once, as the release named it."""
    gone, later = corrected(stages), unproven(stages)
    out = []
    for s in stages:
        for f in s.get("findings") or []:
            if not isinstance(f, dict) or f.get("resolved") or f.get("id") in gone:
                continue
            seq = later.get(f.get("id"), (None,))[0]
            if s["seq"] == seq or (str(f.get("severity") or "").lower() in OPEN_SEVERITIES
                                   and (seq is None or s["seq"] > seq)):
                out.append((s, f))
    return out


def _uncovered(fields: dict, tasks: dict) -> list[str]:
    """Like ``open_points``, without the points for later that have a task or are settled."""
    return open_points({"decision": fields["decision"],
                        **{k: [x for x in fields[k] if _norm(x) not in tasks] for k in ("check_later", "leftover")}}) or []


def finding_label(seq: int, finding: dict) -> str:
    """How the lead names an open finding as a point."""
    return f"Stufe {seq} {finding.get('id') or '?'}"


def _starts_turn(ev: dict) -> bool:
    return ev.get("type") == "busy" and bool(ev.get("busy"))


def working(events: list[dict]) -> Optional[bool]:
    """Is an agent (or its background work) busy in this chat? None = unknown."""
    busy = next((e for e in reversed(events) if e.get("type") == "busy"), None)
    background = next((e for e in reversed(events) if e.get("type") == "bg" and isinstance(e.get("running"), int)), None)
    if busy is None:
        return None
    return bool(busy.get("busy") or (background and background["running"] > 0))


def quiet_s(events: list[dict], now: Optional[float] = None) -> Optional[float]:
    """Seconds since anything happened in the chat; None = busy or unknown."""
    last = _when(events[-1].get("ts")) if events else None
    return None if last is None or working(events) else max(0.0, (time.time() if now is None else now) - last)


def accept_lists(task: dict, new: Optional[dict]) -> Optional[dict]:
    """The lists to store with a summary. Any agent can call that route, so:
    they count only while the task chat is working (it is what saves them), and
    points it named stay until the user wrote or the task went on since."""
    from ..chat import log as chatlog  # late: the chat package imports this one
    channel = projects.task_channel_id(projects.current().id, task["id"])
    events = list(chatlog.iter_tail(channel))
    busy = next((e for e in reversed(events) if e.get("type") == "busy"), None)
    if not (busy and busy.get("busy")):
        new = None
    old = task.get("user_summary_open")
    if open_points(old) and not open_points(new):
        at, changed = _when(old.get("at")), _when(task.get("updated_at"))
        wrote = any(e.get("type") == "user" and (_when(e.get("ts")) or 0) >= (at or 0) for e in events)
        if at is not None and changed is not None and changed <= at and not wrote:
            return {k: old[k] for k in OPEN_FIELDS}
    return new


def _chat_refusals(channel: str, summary_at: Optional[float], now: float) -> list[str]:
    from ..chat import log as chatlog  # late: the chat package imports this one
    if not (chatlog.channel_dir(channel) / "log.jsonl").exists():
        return ["kein Task-Chat"]
    if chatlog.archived(channel):
        return ["Task-Chat ist schon archiviert"]
    events = list(chatlog.iter_tail(channel))
    if not events:
        return ["Task-Chat nicht lesbar"]
    out = []
    if chatlog.open_requests(channel):
        out.append("offene Frage oder Freigabe im Task-Chat")
    at_work = working(events)
    if at_work is None:
        out.append("unklar, ob im Task-Chat noch ein Agent arbeitet")
    elif at_work:
        out.append("im Task-Chat arbeitet noch ein Agent")
    last = _when(events[-1].get("ts"))
    if last is None or now - last < QUIET_S:
        out.append("im Task-Chat war in der letzten Stunde noch etwas los")
    said = [_when(e.get("ts")) for e in events if e.get("type") == "user"]
    if summary_at is not None and any(t is None or t > summary_at for t in said):
        out.append("du hast nach der Zusammenfassung noch etwas geschrieben")
    # An agent that woke up later may have asked or reported something in plain text.
    later = [e for e in events if _starts_turn(e) or e.get("type") in ("error", "question", "permission")]
    if summary_at is not None and any((_when(e.get("ts")) or now) > summary_at for e in later):
        out.append("im Task-Chat ging es nach der Zusammenfassung weiter")
    outcome = {e.get("req_id"): e.get("outcome") for e in events if e.get("type") == "resolved"}
    if any(o in chatlog.EXPIRED_OUTCOMES for o in outcome.values()):
        out.append("eine Frage im Task-Chat ist ohne deine Antwort abgelaufen")
    return out


def _finding_refusals(stages: list[dict], tasks: dict, now: Optional[float] = None) -> list[str]:
    """What the last review, or a stage after it, still names as unresolved.
    Older findings are the review's business: it passed knowing them. A
    medium one may have a follow-up task or be settled since, a worse one stays
    the user's, unless only its proof was missing and the lead has seen it."""
    later = unproven(stages)
    gates = [s["seq"] for s in stages if s["status"] == "done" and s["role"] in agent_roles.GATE_ROLES]
    last = max(gates, default=0)

    def taken(s: dict, f: dict) -> bool:
        how = tasks.get(finding_label(s["seq"], f))
        if str(f.get("severity")).lower() in ("high", "critical"):
            return isinstance(how, str) and later.get(f.get("id"), (None,))[0] == s["seq"]
        return how is not None

    n = sum(1 for s, f in open_findings(stages) if s["status"] == "done" and s["seq"] >= last and not taken(s, f))
    out = [f"offene Befunde im letzten Review oder danach ({n})"] if n else []
    if (due := proof_due(stages)) and due.timestamp() > (time.time() if now is None else now):
        out.append(f"der Nachweis nach dem Rollout ist erst ab {due:%d.%m. %H:%M} möglich")
    return out


def _branch_refusals(task_id: int, stages: list[dict]) -> list[str]:
    st = mirror.worktree_state(task_id)
    repos = st.get("repos") if isinstance(st, dict) else None
    if not isinstance(repos, dict) or not isinstance(st.get("pending"), bool):
        return ["Stand des Task-Branches unbekannt"]
    if st["pending"] or any(not isinstance(r, dict) or r.get("unsaved", r.get("dirty")) or r.get("error")
                            for r in repos.values()):
        return ["Änderungen sind noch nicht (ganz) übernommen"]
    applied = _when(st.get("applied_at"))
    if not st.get("applied") or applied is None:
        return ["kein Nachweis, dass die Änderungen übernommen sind"]
    if st.get("deploy_all") == []:   # over all applies; deploy_repos is only the last one
        return []
    release = next((s for s in reversed(stages) if s["status"] == "done"
                    and s["role"] in agent_roles.CONFIRM_ROLES), None)
    finished = _when((release or {}).get("finished_at"))
    if release is None or release.get("verdict") != "pass" or finished is None or finished < applied:
        return ["keine bestandene Release-Stufe nach dem Übernehmen"]
    return []


USER_STEP = "einen Schritt kannst nur du machen"


def only_paper(task: dict) -> bool:
    """A project with real money in some repos, and this task touches none of them."""
    cat = agent_roles.current()
    ours = cat.LIVE_BOT_REPOS | cat.click_repos()[0]
    known = {cat.normalise_repo(r) for r in task.get("repos") or []}
    return bool(cat.LIVE_BOT_REPOS and known) and None not in known and not ours & known


def _repo_refusals(task: dict) -> list[str]:
    live = agent_roles.LIVE_BOT_REPOS
    if not live:
        return []
    # Also what it really had a worktree of: a re-plan may have dropped a repo
    # from the task whose changes were merged all the same.
    st = mirror.worktree_state(task["id"]) or {}
    repos = [*(task.get("repos") or []), *(st.get("repos") or {}), *(st.get("deploy_all") or [])]
    known = [agent_roles.current().normalise_repo(r) for r in repos]
    if not task.get("repos") or None in known:
        return ["betroffene Repos unbekannt"]
    hit = sorted(live.intersection(known))
    return [f"betrifft ein Live-Repo ({', '.join(hit)})"] if hit else []


def refusals(task: dict, stages: list[dict], lead: dict, now: Optional[float] = None,
             claims: Iterable[dict] = (), settled: Iterable[dict] = ()) -> list[str]:
    """Why this task stays the user's decision ([] = may be closed).
    ``claims``: the lead's {point, task} pairs, see ``covered``;
    ``settled``: its {point, proof} pairs, see ``proven``."""
    now = time.time() if now is None else now
    tid = task["id"]
    if task["status"] != "done":
        return ["Task ist nicht erledigt"]
    if tid in load_config()["reopened"]:
        return ["du hast diesen Task schon einmal wieder geöffnet"]
    out = []
    tasks = {**proven(settled), **covered(tid, claims)}
    # "done" alone proves nothing: it can be set by hand at any point.
    unfinished = [s for s in stages if s["status"] not in ("done", "skipped")]
    ok, _ = tasks_db._finish_rule(stages) if stages else (False, "")
    if unfinished or not ok:
        out.append("nicht alle Stufen sind fertig und bestanden")
    out += _finding_refusals(stages, tasks, now)
    if stage_result.user_steps(task, stages):
        out.append(USER_STEP)
    out += _repo_refusals(task)
    out += _branch_refusals(tid, stages)
    if (triggers.web_dir(projects.current()) / "worktrees" / f"{tid}.apply").exists():
        out.append("„Übernehmen“ läuft noch")
    if task.get("user_paused_at"):
        out.append("von dir pausiert")

    own = task.get("user_summary_open") or {}
    at, changed = _when(own.get("at")), _when(task.get("updated_at"))
    named = open_points(own)
    if named is None or at is None or changed is None or at < changed or not task.get("user_summary"):
        out.append("die Zusammenfassung im Task-Chat sagt nicht eindeutig, dass nichts offen ist")
        at = None
    else:
        out += [f"Task-Chat nennt „{x}“" for x in _uncovered(own, tasks)]
    named = open_points(lead)
    if named is None:
        out.append("der Lead sagt nicht eindeutig, dass nichts offen ist")
    else:
        out += [f"Lead nennt „{x}“" for x in _uncovered(lead, tasks)]
    out += _chat_refusals(projects.task_channel_id(projects.current().id, tid), at, now)
    return out


def cap_reached(rows: Iterable[dict], now: Optional[float] = None) -> bool:
    now = time.time() if now is None else now
    return sum(1 for r in rows if r.get("event") == "closed"
               and now - float(r.get("ts") or 0) < CAP_WINDOW_S) >= MAX_CLOSES


# ---- what the user reads --------------------------------------------------------------

def checked_text(task: dict, stages: list[dict], with_tasks: bool = False, with_proof: bool = False) -> str:
    """The checks in words — from the data, not from the lead."""
    st = mirror.worktree_state(task["id"]) or {}
    release = next((s for s in reversed(stages) if s["status"] == "done"
                    and s["role"] in agent_roles.CONFIRM_ROLES), None)
    n = sum(1 for s in stages if s["status"] == "done")
    parts = [f"{n} Stufe{'n' if n != 1 else ''} fertig und bestanden",
             "übernommen (" + ", ".join(str(x) for x in st.get("applied") or []) + ")",
             f"Release-Stufe {release['seq']} bestanden" if release and st.get("deploy_all") != []
             else "nichts zu deployen",
             "jeder offene Punkt ist erledigt oder hat einen Folge-Task" if with_tasks and with_proof else
             "jeder offene Punkt hat einen Folge-Task" if with_tasks else
             "jeder offene Punkt ist inzwischen erledigt" if with_proof else "Task-Chat und Lead nennen nichts Offenes"]
    return ", ".join(parts)


def _points(task: dict, stages: list[dict], lead: dict) -> set[str]:
    """Every point for later that somebody named for this task."""
    own = task.get("user_summary_open") or {}
    return {_norm(x) for src in (own, lead) for k in ("check_later", "leftover") for x in src.get(k) or []} | {
        finding_label(s["seq"], f) for s in stages for f in s.get("findings") or []
        if isinstance(f, dict) and not f.get("resolved")}


def log_card(task: dict, stages: list[dict], did: str, why: str, follow_ups: list[dict],
             lead: Optional[dict] = None, claims: Iterable[dict] = (), settled: Iterable[dict] = ()) -> dict:
    tid = task["id"]
    named = _points(task, stages, lead or {})
    taken = {p: t for p, t in covered(tid, claims).items() if p in named}
    over = {p: x for p, x in proven(settled).items() if p in named and p not in taken}
    lines = [f"Gemacht: {did}", f"Warum abgeschlossen (Lead): {why}",
             f"Geprüft: {checked_text(task, stages, bool(taken), bool(over))}."]
    if over:
        lines.append("Inzwischen erledigt (Lead):\n" + "\n".join(f"· {p} → {x}" for p, x in over.items()))
    if taken:
        lines.append("Offene Punkte, je mit Folge-Task:\n" + "\n".join(
            f"· {p} → #{t['id']} {t['title']} ({t['status']})" for p, t in taken.items()))
        follow_ups = [f for f in follow_ups if f["id"] not in {t["id"] for t in taken.values()}]
    if follow_ups:
        lines.append("Folge-Tasks: " + ", ".join(f"#{f['id']} {f['title']} ({f['status']})" for f in follow_ups))
    return {"title": f"Automatisch abgeschlossen: #{tid} {task['title']}"[:200], "text": "\n\n".join(lines),
            "source": "autopilot", "level": "info",
            "buttons": [[{"label": "Wieder öffnen", "data": f"unarchive:{tid}"}]]}


def _objected(task_id: int, since: float) -> bool:
    """The user still did something in the task chat after the autopilot
    would have closed it (wrote, or tapped more than "Abschließen")."""
    from ..chat import log as chatlog
    channel = projects.task_channel_id(projects.current().id, task_id)
    for ev in chatlog.iter_tail(channel):
        if (_when(ev.get("ts")) or 0) <= since:
            continue
        if ev.get("type") == "user" or (ev.get("type") == "command"
                                        and not str(ev.get("text") or "").startswith("archive:")):
            return True
        if (ev.get("type") == "resolved" and not str(ev.get("req_id") or "").startswith("card:")
                and ev.get("outcome") not in chatlog.EXPIRED_OUTCOMES):
            return True   # answered a question
    return False


def status() -> dict:
    from . import autorelease, autostart, decide  # late: they build on this module
    cfg, rows = load_config(), audit()
    first: dict[int, float] = {}
    for r in rows:
        if r.get("event") == "would_close":
            first.setdefault(int(r["task"]), float(r["ts"]))
    known = {int(r["task"]) for r in rows if r.get("event") == "objection"}
    for t, ts in first.items():
        if t not in known and _objected(t, ts):
            known.add(t)
            record("objection", task=t)   # the chat may move on, the objection stays
    objections = sorted(known)
    shown = [r for r in rows if r.get("event") in ("closed", "failed", "reopened", "switch", "retest", "started", "start_failed",
                                                "start_switch", "releasing", "released", "release_failed", "release_held", "release_switch", "stuck")]
    return {"on": cfg["on"], "note": cfg["note"], "max_closes": MAX_CLOSES,
            "trial": {"cases": len(first), "needed": TRIAL_CASES, "objections": objections},
            "answers": decide.status(rows), "start": autostart.status(cfg, rows),
            "release": autorelease.status(cfg, rows), "release_trial": autorelease.trial(rows), "log": shown[-20:][::-1]}
