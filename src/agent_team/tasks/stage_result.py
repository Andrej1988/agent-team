"""Parsers for the machine-readable tail of a pipeline agent's output.

Every stage ends its turn with ``# Stage result`` followed by a fenced JSON
block; the orchestrator ends with ``# Plan`` + JSON. Both are parsed here,
on the backend, so the state machine in ``tasks_db`` can be unit-tested
without the worker and so the worker stays a thin "run agent, post text"
loop.

Fallback rule (same failure class as the spend-limit notice that once
completed a task): anything that does not parse must **never** advance the
pipeline. An unparseable stage result becomes ``needs_input`` with a
generated question; an unparseable plan fails the planning run.

The *last* marker and the *last* JSON fence after it win: role prompts quote
the output template, and models routinely echo it in their scratch text
before writing the real one.
"""

from __future__ import annotations

import json
import re
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from . import red_lines, service_lock

BERLIN = ZoneInfo("Europe/Berlin")
STAGE_RESULT_MARKER = "# Stage result"
PLAN_MARKER = "# Plan"

VERDICTS = ("pass", "fail", "needs_input", "blocked", "wait")

# First words of the message a parked stage resumes with (verdict ``wait``):
# the worker must not present it as an answer of the user.
WAIT_OVER_MARK = "[Automatic: the wait time you asked for is over]"
# First words of an answer an agent sent (task chat, internal network): the
# worker must not present it as the user's own decision.
AGENT_ANSWER_MARK = "[Answer passed on by an agent, not typed or tapped by the user]"

# task_stages.released_by of a release nobody tapped (autorelease.py), and how
# the error of such a release starts when it ended before anything was live.
BY_AUTOPILOT = "autopilot"
NOTHING_YET = "Vor dem Ausrollen abgebrochen, live ist nichts geändert."
# … because an agent had to combine the branch with the live one: what would go
# live now is not what was checked, so it is checked again (db._check_again).
MERGED_ANEW = f"{NOTHING_YET} Der Live-Stand hatte sich so geändert, dass ein Agent beide Stände zusammenführen musste:"

# Answer to "the tests could not be measured": the worker repeats only its test
# gate on the finished stage, no agent runs (worker.stage_one).
RETEST_OPTION = "Tests noch einmal messen (der Agent läuft nicht noch einmal)"

# Answers to a question about waiting (tasks/db.py); the second one only where
# the stage named no valid time.
WAIT_OPTION_NOW = "Nicht länger warten, jetzt weitermachen"
WAIT_OPTION_NEW_TIME = "Noch einmal starten und einen gültigen Zeitpunkt nennen"

# Questions the app asks itself: German, for somebody who did not follow the
# task. They say what happened, what an answer does and what happens without.
UNPARSEABLE_QUESTION = "Das Ergebnis dieser Stufe konnte die App nicht lesen. Wie soll es weitergehen?"
UNPARSEABLE_BACKGROUND = (
    "Der Agent dieser Stufe hat aufgehört, aber sein Abschluss fehlt oder hat nicht die vorgeschriebene "
    "Form. Die App weiß deshalb nicht, ob die Arbeit fertig ist, und startet nichts Weiteres. "
    "Was der Agent gemacht hat, steht in seinen Nachrichten in diesem Task.\n\n"
    "Mit einer eigenen Antwort läuft die Stufe weiter und muss ihr Ergebnis neu aufschreiben. Es reicht zum "
    "Beispiel: „Bitte das Ergebnis noch einmal vollständig aufschreiben.“ „Überspringen“ (falls angeboten) "
    "lässt die Stufe unfertig liegen; die nächste startet erst, wenn du sie danach freigibst. Ohne Antwort bleibt der Task hier stehen."
)
NO_QUESTION = ("Die Stufe braucht eine Entscheidung von dir, hat aber keine Frage dazu aufgeschrieben. "
               "Was soll sie tun?")

STEPS_UNPLACED = "Die Stufe nennt dir dazu Schritte, aber nicht, zu welcher Antwort sie gehören:"

_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*[ \t]*\r?\n(.*?)```", re.S)


@dataclass
class StageResult:
    verdict: str
    summary: str = ""
    findings: list[dict] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    # needs_input: ready-made answers the user can tap (first = recommendation).
    options: list[str] = field(default_factory=list)
    # needs_input: the matter in simple words, and per option what happens then
    # (parallel to ``options``, "" = nothing said; [] = nothing said at all).
    background: str = ""
    option_details: list[str] = field(default_factory=list)
    # needs_input, parallel to ``options``: what only the user can do before
    # that answer is true, as exact steps ("" = nothing; answers.py).
    option_steps: list[str] = field(default_factory=list)
    # There were steps, but not one entry per option: they stand in the background.
    steps_lost: bool = False
    # needs_input: the card explains itself; else the task chat's lead does.
    explained: bool = False
    # Set by db._check_wait: the first option keeps the stage waiting until then.
    keep_until: Optional[datetime] = None
    artifacts: list[str] = field(default_factory=list)
    # Numbers a metric gate checks (team.yaml metric_gates), e.g.
    # {"oos_sharpe": 1.3, "max_drawdown_pct": 18.0}. Non-numeric values dropped.
    metrics: dict = field(default_factory=dict)
    next_hint: str = ""
    # The adviser: legal texts change in their wording alone, or only in the
    # users' favour (db._note_advised).
    wording_only: bool = False
    in_users_favour: bool = False
    # The checker: what the change deletes is the right data alone (db._checkup).
    deletes_right: bool = False
    # A release: services that contain the change and stay as they are, with the reason (worker/affected.py).
    not_rolled_out: dict[str, str] = field(default_factory=dict)
    # needs_input of a release stage: the services its first answer opens (service_lock.py).
    unlock: list[str] = field(default_factory=list)
    # wait: when the stage wants to go on (no offset = Europe/Berlin, see db).
    wait_until: Optional[datetime] = None
    # False when the fallback fired (no marker / no JSON / bad verdict).
    parsed: bool = True


def _last_json_object(text: str, marker: str) -> Optional[dict]:
    """The last fenced JSON object after the last occurrence of ``marker``.
    Falls back to the outermost ``{...}`` in that tail when the model forgot
    the fence."""
    if not text:
        return None
    idx = text.rfind(marker)
    if idx < 0:
        return None
    tail = text[idx + len(marker):]
    for block in reversed(_FENCE_RE.findall(tail)):
        obj = _loads(block)
        if isinstance(obj, dict):
            return obj
    start = tail.find("{")
    end = tail.rfind("}")
    if 0 <= start < end:
        obj = _loads(tail[start:end + 1])
        if isinstance(obj, dict):
            return obj
    return None


# Models writing JSON sometimes shell-escape apostrophes (`'\''` or `\'`),
# which is invalid JSON and once parked a finished reviewer stage as
# needs_input (task #92 stage 7). Only an *unescaped* backslash before `'`
# is rewritten, so a valid `\\'` (literal backslash + quote) is untouched.
_SHELL_QUOTE_RE = re.compile(r"'\\''")
_BAD_APOS_ESCAPE_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\'")


def _loads(s: str) -> Any:
    s = s.strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    repaired = _BAD_APOS_ESCAPE_RE.sub(r"\1'", _SHELL_QUOTE_RE.sub("'", s))
    if repaired != s:
        try:
            return json.loads(repaired)
        except Exception:
            pass
    fixed = _escape_inner_quotes(repaired)
    if fixed != repaired:
        try:
            return json.loads(fixed)
        except Exception:
            return None
    return None


def _escape_inner_quotes(s: str) -> str:
    """Escape a bare ``"`` inside a JSON string (German quotes written as
    ``„word"`` once parked task #400 stage 1). A quote closes a string only
    when the next non-space character is structural (``, } ] :``) or the text
    ends; otherwise it is part of the text."""
    out: list[str] = []
    in_str = False
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if not in_str:
            if c == '"':
                in_str = True
            out.append(c)
        elif c == "\\" and i + 1 < n:
            out.append(c)
            out.append(s[i + 1])
            i += 1
        elif c == '"':
            j = i + 1
            while j < n and s[j] in " \t\r\n":
                j += 1
            if j >= n or s[j] in ",}]:":
                in_str = False
                out.append(c)
            else:
                out.append('\\"')
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _str_list(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v.strip()] if v.strip() else []
    if isinstance(v, (list, tuple)):
        out: list[str] = []
        for item in v:
            if isinstance(item, str):
                if item.strip():
                    out.append(item.strip())
            elif isinstance(item, dict):
                # tolerate {"text": ...} / {"question": ...}
                t = item.get("text") or item.get("question") or item.get("path")
                if isinstance(t, str) and t.strip():
                    out.append(t.strip())
        return out
    return [str(v)]


def _step(v: Any) -> str:
    """One step of the user, also where a model wrote its lines as a list or its parts as fields."""
    if isinstance(v, dict):
        v = list(v.values())
    if isinstance(v, (list, tuple)):
        return "\n".join(x for x in map(_step, v) if x)
    return v.strip() if isinstance(v, str) and not _NO_STEPS.fullmatch(v.strip()) else ""


def _steps(v: Any) -> list[str]:
    return [x for x in map(_step, v if isinstance(v, (list, tuple)) else [v]) if x]


def _options(raw: Any, *beside: Any) -> tuple[list[str], ...]:
    """The answers, and each list ``beside`` them (what an answer does, the
    user's own steps). Such a list counts only if it is exactly as long as the
    raw options: otherwise nobody knows which entry belongs to which."""
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
        beside = tuple([b] if isinstance(b, str) else b for b in beside)
    fits = [isinstance(b, (list, tuple)) and len(b) == len(raw) for b in beside]
    rows = [(texts[0], *(" ".join(_str_list([b[i]])) if ok else "" for b, ok in zip(beside, fits)))
            for i, item in enumerate(raw) if (texts := _str_list([item] if isinstance(item, (str, dict)) else item))][:4]
    lists = [[row[n] for row in rows] for n in range(1 + len(beside))]
    return (lists[0], *(x if any(x) else [] for x in lists[1:]))


# "Nothing to do for this one", written out instead of left empty.
_NO_STEPS = re.compile(r"[-–—. ]*|\(?(?:keine?s?|nichts|nicht|none|n/?a|entfällt|du musst nichts)"
                       r"(?: (?:schritte?|aktion|nötig|notwendig|erforderlich|zu|tun|machen|weiter))*[.!]?\)?", re.I)


def with_summary(text: str, summary: str) -> str:
    """An explanation of the app plus what the stage itself reported."""
    return f"{text}\n\nDie Stufe selbst schreibt dazu:\n{summary.strip()}" if summary.strip() else text


def unusable_wait(res: "StageResult", why: str) -> None:
    """The stage wants to wait, but not until a time the app can use."""
    res.verdict = "needs_input"
    res.questions = ["Die Stufe will warten, aber ihr Zeitpunkt fehlt oder ist ungültig. Wie soll es weitergehen?"]
    res.background = with_summary(
        f"Diese Stufe will mit dem Rest ihrer Arbeit warten. Dafür braucht die App Datum und Uhrzeit, {why}. "
        "Ohne gültigen Zeitpunkt kann die App sie nicht von selbst wieder starten. Ohne Antwort bleibt der "
        "Task hier stehen.", res.summary)
    res.options = [WAIT_OPTION_NEW_TIME, WAIT_OPTION_NOW]
    res.option_details = [
        "Empfohlen: Die Stufe startet kurz, nennt Datum und Uhrzeit und wartet dann. Mehr soll sie dabei nicht tun.",
        "Die Stufe startet sofort und soll den Rest gleich erledigen, obwohl sie selbst noch warten wollte. "
        "Das kann zu früh sein, und was sie dann tut, lässt sich vielleicht nicht zurücknehmen."]
    res.explained = True


def _normalise_findings(v: Any, role_prefix: str = "F") -> list[dict]:
    """Findings need stable ids so a gate can notice the same unresolved
    issue being raised twice. Strings get synthetic ids; dicts keep theirs."""
    if not isinstance(v, (list, tuple)):
        return []
    out: list[dict] = []
    for i, item in enumerate(v, start=1):
        if isinstance(item, str):
            if item.strip():
                out.append({"id": f"{role_prefix}-{i}", "severity": "med",
                            "text": item.strip(), "resolved": False})
            continue
        if not isinstance(item, dict):
            continue
        text = item.get("text") or item.get("finding") or item.get("summary") or ""
        # "F-1" of one stage and "F-1" of the next are not the same step of the user.
        own = f"USER-{zlib.crc32(str(text).encode()):08x}" if item.get("by_user") is True else f"{role_prefix}-{i}"
        fid = str(item.get("id") or own).strip()
        sev = str(item.get("severity") or "med").strip().lower()
        if sev not in ("high", "med", "low"):
            sev = "med"
        out.append({
            "id": fid,
            "severity": sev,
            "text": str(text).strip(),
            "resolved": bool(item.get("resolved", False)),
            # Still true, but no more work: the release stage itself corrects it.
            **({"by_release": True} if item.get("by_release") is True else {}),
            # A step no stage can do: the text is what the user has to do (``user_steps``).
            **({"by_user": True} if item.get("by_user") is True else {}),
            # The release is live, what shows it only comes later.
            **({"proof_from": when} if (when := _proof_time(item)) else {}),
        })
    return out


def release_owes(stages: list[dict], seq: int) -> dict[str, str]:
    """id -> text of the findings the release stage ``seq`` is there to correct:
    last named by a stage before it as open and ``by_release``."""
    out: dict[str, str] = {}
    for s in sorted((s for s in stages if s["seq"] < seq and s["status"] == "done"), key=lambda s: s["seq"]):
        for f in s.get("findings") or []:
            if not isinstance(f, dict) or not f.get("id"):
                continue
            out.pop(f["id"], None)
            if f.get("by_release") and not f.get("resolved"):
                out[f["id"]] = str(f.get("text") or "")
    return out


def user_findings(stages: list[dict]) -> list[dict]:
    """The open ``by_user`` findings, each as it was last worded."""
    found: dict[str, dict] = {}
    for s in sorted(stages, key=lambda s: s["seq"]):
        for f in s.get("findings") or []:
            if not isinstance(f, dict):
                continue
            if f.get("resolved"):
                found.pop(f.get("id"), None)
            elif f.get("by_user") and str(f.get("text") or "").strip():
                found[f.get("id")] = f
    return list(found.values())


def user_steps(task: dict, stages: list[dict]) -> list[str]:
    """What no stage of this task can do and the user does (answers.py): named
    by the plan, and by the stages as a finding."""
    return list(dict.fromkeys([*((task.get("plan") or {}).get("user_steps") or []),
                               *(str(f["text"]).strip() for f in user_findings(stages))]))


# What worker/release_watch.py says when the services are as they were before a failed release.
ALL_BACK = "Danach laufen wieder alle Dienste."
NOTHING_BACK = "Kein Dienst lief mit einem neuen Image, es gab nichts zurückzusetzen."


def put_back(stage: dict) -> bool:
    """Did a failed release leave the services as they were? By the finding
    the backend adds last (db._release_gate), not by the agent's words."""
    last = (stage.get("findings") or [None])[-1]
    text = str(last.get("text") or "") if isinstance(last, dict) and last.get("id") == "ROLLOUT" else ""
    ran = "die Dienste liefen aber" in text     # nothing to put back, but only because all is well
    return "ACHTUNG" not in text and (ALL_BACK in text or ran and NOTHING_BACK in text)


PROOF_MAX_DAYS = 7
_PROOF_SLACK = timedelta(hours=1)   # the worker asks first, the backend minutes later


def proof_from(finding: dict) -> Optional[datetime]:
    """When an open finding can be looked at (a job has to run first), or None."""
    when = _datetime(finding.get("proof_from")) if not finding.get("resolved") else None
    return when and (when if when.tzinfo else when.replace(tzinfo=BERLIN)).astimezone(BERLIN)


def _proof_time(item: dict) -> str:
    """``proof_from`` as it is stored; "" for a time that the app cannot use:
    such a finding counts as not corrected."""
    when, now = proof_from(item), datetime.now(BERLIN)
    ok = when and now - _PROOF_SLACK <= when <= now + timedelta(days=PROOF_MAX_DAYS) + _PROOF_SLACK
    return when.isoformat(timespec="minutes") if ok else ""


def not_corrected(owes: dict[str, str], findings: list[dict]) -> list[str]:
    """Ids of ``owes`` that the release reports neither as resolved nor as provable only later."""
    state = {f.get("id"): bool(f.get("resolved")) or proof_from(f) is not None for f in findings if isinstance(f, dict)}
    return sorted(i for i in owes if not state.get(i))


def parse_stage_result(text: str, role_prefix: str = "F") -> StageResult:
    """Parse the ``# Stage result`` block. Never raises; the fallback is a
    ``needs_input`` verdict carrying ``UNPARSEABLE_QUESTION``."""
    obj = _last_json_object(text or "", STAGE_RESULT_MARKER)
    if obj is None:
        return StageResult(
            verdict="needs_input", summary="(kein lesbares Ergebnis)",
            questions=[UNPARSEABLE_QUESTION], background=UNPARSEABLE_BACKGROUND, parsed=False,
        )
    verdict = str(obj.get("verdict") or "").strip().lower()
    if verdict not in VERDICTS:
        summary = str(obj.get("summary") or "").strip()
        return StageResult(
            verdict="needs_input",
            summary=summary or "(unbekanntes Urteil)",
            findings=_normalise_findings(obj.get("findings"), role_prefix),
            questions=[f"Die Stufe meldet ein Urteil, das die App nicht kennt ({verdict or 'leer'}). "
                       "Wie soll es weitergehen?"],
            background=with_summary(UNPARSEABLE_BACKGROUND, summary),
            artifacts=_str_list(obj.get("artifacts")),
            parsed=False,
        )
    summary = str(obj.get("summary") or "").strip()
    questions = _str_list(obj.get("questions"))
    options, details, steps, background, explained, lost = [], [], [], "", False, ""
    wait_until = _datetime(obj.get("wait_until")) if verdict == "wait" else None
    if verdict == "needs_input":
        told = obj.get("option_steps")
        told = [_step(x) for x in told] if isinstance(told, (list, tuple)) else _step(told)
        options, details, steps = _options(obj.get("options"), obj.get("option_details"), told)
        raw = obj.get("background")
        background = "\n".join(_str_list(raw)) if isinstance(raw, (str, list)) else ""
        # Bare answers explain nothing: then the lead does.
        explained = bool(background and questions and len(details) == len(options) and all(details))
        if lost := "" if steps else "\n\n".join(_steps(told)):
            background = f"{background}\n\n{STEPS_UNPLACED}\n{lost}".strip()
        questions = questions or [NO_QUESTION]
    res = StageResult(
        verdict=verdict,
        summary=summary,
        findings=_normalise_findings(obj.get("findings"), role_prefix),
        questions=questions,
        options=options,
        option_details=details,
        option_steps=steps,
        steps_lost=bool(lost),
        background=background,
        explained=explained,
        artifacts=_str_list(obj.get("artifacts")),
        next_hint=str(obj.get("next_hint") or "").strip(),
        **{k: obj.get(k) is True for k in ("wording_only", "in_users_favour", "deletes_right")},
        not_rolled_out=_reasons(obj.get("not_rolled_out")),
        unlock=service_lock.names(obj.get("unlock")) if verdict == "needs_input" else [],
        parsed=True,
        metrics=_metrics(obj.get("metrics")),
        wait_until=wait_until,
    )
    if verdict == "wait" and wait_until is None:
        raw = str(obj.get("wait_until") or "")[:60]
        unusable_wait(res, f"genannt hat sie „{raw}“" if raw else "sie hat keinen genannt")
    return res


def _reasons(raw: Any) -> dict[str, str]:
    rows = raw.items() if isinstance(raw, dict) else ()
    return {str(k).strip("` "): " ".join(v.split())[:200] for k, v in rows if isinstance(v, str) and len(v.strip()) >= 5}


def _datetime(raw: Any) -> Optional[datetime]:
    """Date AND time; a bare date or clock time is ambiguous -> None."""
    if not isinstance(raw, str) or not re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", raw.strip()):
        return None
    try:
        return datetime.fromisoformat(raw.strip())
    except ValueError:
        return None


def _metrics(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if isinstance(v, bool):
            continue
        try:
            out[str(k)] = float(v)
        except (TypeError, ValueError):
            continue
    return out


# ---------------------------------------------------------------------------
# Orchestrator plan
# ---------------------------------------------------------------------------

def _int_or_none(v: Any) -> Optional[int]:
    try:
        if v is None or v == "":
            return None
        return int(v)
    except (TypeError, ValueError):
        return None


def _float_or_none(v: Any) -> Optional[float]:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_plan(text: str) -> Optional[dict]:
    """Parse the ``# Plan`` block. Returns ``None`` when there is nothing
    usable (caller fails the planning run). Roles are *not* validated here —
    ``tasks_db._normalise_stages`` does that against the catalog."""
    obj = _last_json_object(text or "", PLAN_MARKER)
    if obj is None:
        return None
    raw_stages = obj.get("stages")
    stages: list[dict] = []
    if isinstance(raw_stages, (list, tuple)):
        for item in raw_stages:
            if isinstance(item, str):
                stages.append({"role": item.strip().lower(), "goal": "", "model": None})
            elif isinstance(item, dict):
                role = str(item.get("role") or "").strip().lower()
                if not role:
                    continue
                model = item.get("model")
                stages.append({
                    "role": role,
                    "goal": str(item.get("goal") or "").strip(),
                    "model": (str(model).strip() or None) if isinstance(model, str) else None,
                })
    conclusion = obj.get("conclusion")
    conclusion = str(conclusion).strip().lower() if isinstance(conclusion, str) else None
    if conclusion not in ("done", "blocked"):
        conclusion = None
    # Repos the plan touches (like refine's `# Repos:` line). None = key
    # absent (leave the task's selection alone); [] = explicitly none.
    raw_repos = obj.get("repos")
    repos: Optional[list[str]]
    if raw_repos is None:
        repos = None
    elif isinstance(raw_repos, str):
        repos = [r.strip() for r in raw_repos.split(",") if r.strip() and r.strip() != "-"]
    else:
        repos = _str_list(raw_repos)
    # Optional proposal for a brand-new sub-repo when nothing existing fits.
    new_repo: Optional[dict] = None
    nr = obj.get("new_repo")
    if isinstance(nr, str) and nr.strip():
        new_repo = {"name": nr.strip().lower(), "based_on": "", "reason": ""}
    elif isinstance(nr, dict) and str(nr.get("name") or "").strip():
        new_repo = {
            "name": str(nr.get("name")).strip().lower(),
            "based_on": str(nr.get("based_on") or "").strip().lower(),
            "reason": str(nr.get("reason") or "").strip(),
        }
    return {
        "stages": stages,
        "repos": repos,
        "new_repo": new_repo,
        "exit_criteria": _str_list(obj.get("exit_criteria")),
        "max_rounds": _int_or_none(obj.get("max_rounds")),
        "max_stages": _int_or_none(obj.get("max_stages")),
        "budget_usd": _float_or_none(obj.get("budget_usd")),
        "rationale": str(obj.get("rationale") or obj.get("reason") or "").strip(),
        "conclusion": conclusion,
        "touches": red_lines.from_plan(obj.get("touches")),
        # What only the user can do; None = not said (the last word stands).
        "user_steps": _steps(obj["user_steps"]) if obj.get("user_steps") is not None else None,
        # Optional estimate (low/medium/high + reason) -> task complexity.
        "complexity": str(obj.get("complexity") or "").strip(),
        "complexity_reason": str(obj.get("complexity_reason") or "").strip(),
    }
