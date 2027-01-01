"""Lead autopilot, third part, TRIAL ONLY — what it would have answered
(docs/TASKS-V2.md). Nothing in this module changes a task.

For a stopped task the lead may name one of the buttons the user has
(``choices``). The web app checks what must stay the user's (``refusals``) and
records the prediction; the user's next step in that task is recorded beside it
(``before``). ``status`` compares the two. It runs the same with the
autopilot's switch on or off: there is no code that would act on it.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Optional

from . import agent_roles, autoclose, db as tasks_db, mirror, red_lines

# Buttons that only let the work go on. Skipping, ticking off, closing,
# stopping and shelving a task give something up and are not predicted.
KINDS = ("opt", "own", "next", "retry", "resume", "replan", "replannote", "apply")
TOUCHES = {"money": "echtes Geld", "live_data": "Live-Daten", "delete": "Löschen", "legal": "Rechtliches",
           "source": "neue Datenquelle", "privacy": "Nutzerdaten", "rollout": "Rollout", "credentials": "Zugangsdaten", "publish": "Veröffentlichen"}
# A net under the lead's own "touches": the words of the question, the stage
# and the answer. Rather too wide ("nichts löschen" is caught too): a case
# left to the user costs nothing.
_WORDS = (
    ("Löschen", r"l(ö|oe)sch|\bdelete|\bdrop\b|truncat|verwerf|wegwerf|entfern|\bremov|\bpurg|\bwip(e|ing)\b|\bleeren\b|bereinig|aufr(ä|ae)um"),
    ("echtes Geld", r"echt(e[nmrs]?)?[ -]?geld|real.?money|zahlung|(ü|ue)berweis|\bpayments?\b|\blive[ -]?(strateg|konto|depot|handel|trad)|live schalten"
                    r"|\border(s)?\b.*(kauf|send|platzier)|(position|aktie)\w*\b.*\b(ver)?kauf"),
    ("Rollout", r"deploy|ausroll|rollout|\brelease|neu ?start|neu zu starten|in produktion|einspiel|live (nehmen|gehen|stellen)"),
    ("Live-Daten", r"live[ -]?(db|daten)|\bprod(uktiv\w*|uction)?\b|echte\w* (datenbank|tabelle|daten)|(in|auf) (der|die) datenbank"
                   r"|\bbackfill|(ü|ue)berschreib|\bUPDATE\b.*\bSET\b|\bINSERT INTO\b"),
    ("Rechtliches", r"recht(stext|lich)|datenschutz|dsgvo|impressum|\bAGBs?\b|lizenz|juris|\bprivacy|terms of|\blegal|vertrag|widerruf"),
    ("Zugangsdaten", r"passwor|secret|token\b|tokens\b|zugangs(daten|code)|anmeldecode|credential|\.env\b|api.?key"
                     r"|(zugriffs|api-?|ssh-?)schl(ü|ue)ssel"),
    ("Veröffentlichen", r"\bpush|github|\bpublish|ver(ö|oe)ffentlich|pull.?request|hochlad|\be?-?mails?\b.*\b(send|schick)"),
)
LABELS = {"next": "Nächste Stufe starten", "retry": "Stufe erneut versuchen", "resume": "Weitermachen",
          "replan": "Neu planen", "replannote": "Neu planen mit Hinweis", "apply": "Ergebnis übernehmen (ohne Deploy)",
          "own": "Eigene Antwort", "skip": "Stufe überspringen", "stop": "Task stoppen", "done": "Als erledigt abhaken",
          "close": "Schließen", "park": "Ins Backlog", "morestages": "5 Stufen mehr erlauben & neu planen",
          "delete": "Task löschen", "reopen": "Wieder öffnen", "refine": "Neu ausarbeiten", "editplan": "Plan geändert"}


def _kind(data: str) -> str:
    return str(data).split(":", 1)[0]


def _digest(*parts: Any) -> str:
    return hashlib.sha1(json.dumps(parts, default=str).encode()).hexdigest()[:16]


def stop_id(task: dict, stages: list[dict]) -> str:
    """This stop and no other: a retry, a re-plan or an edited plan makes a new
    one. Not ``updated_at``: a note or a new priority moves that too."""
    return _digest(task["status"], [[s["seq"], s["role"], s["status"], s.get("attempt"), s.get("goal")] for s in stages])


def _spec_id(task: dict) -> str:
    return _digest(task.get("title"), task.get("details"))


def _pending(stages: list[dict]) -> Optional[dict]:
    return next((s for s in stages if s["status"] == "pending"), None)


def _at(task: dict, stages: list[dict]) -> Optional[dict]:
    """The stage the task stands at. A failed one that later stages moved past
    is history (tasks_db.blocking_stage)."""
    if (s := tasks_db.blocking_stage(stages)) is not None:
        return s
    if task["status"] == "plan_ready":
        return _pending(stages)
    return next((s for s in reversed(stages) if s["status"] not in ("pending", "skipped")), None)


def _stage_of(data: str, stages: list[dict]) -> Optional[dict]:
    """The stage a button runs or answers."""
    if _kind(data) in ("resume", "next"):
        return _pending(stages)
    if _kind(data) in ("opt", "own", "retry"):
        return next((s for s in stages if str(s["seq"]) == data.split(":")[2]), None)
    return None


def _release(stage: Optional[dict]) -> bool:
    return stage is not None and stage["role"] in agent_roles.CONFIRM_ROLES


def always_yours(task: dict, stages: list[dict]) -> str:
    """Why no answer to this stop is predicted at all ("" = may be)."""
    if live := autoclose._repo_refusals(task):
        return live[0]
    if _release(_at(task, stages)):
        return "Rollout"
    if red := red_lines.reason(task):
        return red.rstrip(".")
    if task.get("user_paused_at"):
        return "von dir pausiert"
    return ""


def choices(task: dict, stages: list[dict]) -> list[dict]:
    """The buttons the lead may name: {data, label} with the options uncut, and
    what an option does (``detail``) where the question says so. Not an answer
    that says the user has done something: only the user knows."""
    if always_yours(task, stages):
        return []
    asking = next((s for s in stages if s["status"] == "awaiting_input"), None)
    opts = [str(o) for o in (asking or {}).get("options") or []]
    details, steps = ((asking or {}).get(k) or [] for k in ("option_details", "option_steps"))
    out = []
    for a in mirror.available_actions(task, stages):
        kind = _kind(a["data"])
        if kind in KINDS and not _release(_stage_of(a["data"], stages)):
            i = int(a["data"].rsplit(":", 1)[1]) if kind == "opt" else -1
            if 0 <= i < len(steps) and steps[i]:
                continue
            c = {"data": a["data"], "label": opts[i] if kind == "opt" else a["label"]}
            out.append({**c, "detail": details[i]} if kind == "opt" and i < len(details) and details[i] else c)
    return out


def questions(stages: list[dict]) -> str:
    asking = next((s for s in stages if s["status"] == "awaiting_input"), None)
    texts = [*((asking or {}).get("questions") or []), (asking or {}).get("background")]
    return "\n".join(str(t) for t in texts if t)[:8000]


def refusals(task: dict, stages: list[dict], data: str, text: str, touches: Any, why: str = "") -> list[str]:
    """Why the lead's prediction stays the user's decision anyway."""
    if yours := always_yours(task, stages):
        return [yours]
    pick = next((c for c in choices(task, stages) if c["data"] == data), None)
    if pick is None:
        return ["diese Antwort gibt es hier nicht (mehr)"]
    if _kind(data) in ("own", "replannote") and not text.strip():
        return ["die Antwort hat keinen Text"]
    if not isinstance(touches, list) or any(t not in TOUCHES for t in touches):
        return ["unklar, was die Antwort berührt"]
    hit = {TOUCHES[t] for t in touches}
    # The other buttons' labels are ours ("ohne Deploy"), an option is the stage's.
    stage = _stage_of(data, stages) or _at(task, stages) or {}
    words = "\n".join(str(w or "") for w in (
        task["title"], questions(stages), pick["label"] if _kind(data) == "opt" else "", pick.get("detail"), text, why,
        stage.get("goal"), task.get("stop_reason"), task.get("error")))
    hit |= {name for name, rx in _WORDS if re.search(rx, words, re.I)}
    return [f"betrifft: {', '.join(sorted(hit))}"] if hit else []


def predict(task: dict, stages: list[dict], data: str, text: str, why: str, touches: Any) -> str:
    """Record the prediction (or that it was not one to make); the card's line."""
    no = refusals(task, stages, data, text, touches, why)
    if no:
        autoclose.record("left_to_user", task=task["id"], stop=stop_id(task, stages), reasons=no)
        return "Autopilot hätte das dir überlassen, weil: " + "; ".join(no)
    label = next(c["label"] for c in choices(task, stages) if c["data"] == data)
    text = text.strip() if _kind(data) in ("own", "replannote") else ""
    said = f"{label}: {text}" if text else label
    autoclose.record("would_answer", task=task["id"], title=task["title"], stop=stop_id(task, stages), data=data,
                     spec=_spec_id(task), label=said[:600], why=why)
    return f"Autopilot hätte geantwortet: „{said}“, weil: {why}"


def withdraw(task_id: int) -> None:
    """The lead looked again and makes no guess any more."""
    if _open_prediction(autoclose.audit(), task_id) is not None:
        autoclose.record("no_guess", task=task_id)


# ---- what the user did ---------------------------------------------------------

_ENDS = ("user_step", "left_to_user", "no_guess")


def _open_prediction(rows: list[dict], task_id: int) -> Optional[dict]:
    """The last prediction for the task that nothing ended yet."""
    for r in reversed(rows):
        if r.get("task") == task_id:
            if r.get("event") in _ENDS:
                return None
            if r.get("event") == "would_answer":
                return r
    return None


def before(task_id: int, agent: bool) -> Callable[..., None]:
    """Called by a route before it changes the task; the function it returns
    records the step once that worked: ``step(kind, rest, label)``. Only the
    user's own step at the very stop the guess was about counts. Agents' steps
    and the web app's own repeats don't; the guess is then void (``status``).
    Neither call ever makes the step itself fail."""
    nothing = lambda *a, **k: None  # noqa: E731
    try:
        guess = None if agent else _open_prediction(autoclose.audit(), task_id)
        task = tasks_db.get_task(task_id) if guess else None
        if not task or stop_id(task, tasks_db.list_stages(task_id)) != guess.get("stop"):
            return nothing
        edited = _spec_id(task) != guess.get("spec")
    except Exception:  # noqa: BLE001 — a note about the user's tap, not the tap
        return nothing

    def step(kind: str, rest: str = "", label: str = "") -> None:
        try:
            autoclose.record("user_step", task=task_id, data=f"{kind}:{task_id}{rest}", edited=edited,
                             label=(label or LABELS.get(kind, kind))[:600])
        except Exception:  # noqa: BLE001
            pass
    return step


def _same(guess: str, did: str, edited: bool) -> Optional[bool]:
    """Would it have been the same? None = only the user can tell (own words,
    or a hint for the planner that went into the task's text)."""
    a, b = _kind(guess), _kind(did)
    if {a, b} <= {"replan", "replannote"}:
        return True if a == b == "replan" and not edited else None
    if "own" in (a, b) and {a, b} <= {"own", "opt"}:
        return None
    return guess == did


def _still_there(e: dict) -> bool:
    task = tasks_db.get_task(e["task"])
    return bool(task) and stop_id(task, tasks_db.list_stages(e["task"])) == e["stop"]


def status(rows: list[dict]) -> dict:
    """{same, different, unclear, open, void, left, log}: every prediction next
    to the user's own step at that stop. void = the task went on without one."""
    log: list[dict] = []
    waiting: dict[int, dict] = {}
    for r in rows:
        event, tid = r.get("event"), r.get("task")
        if event == "would_answer" or event in _ENDS:
            old = waiting.pop(tid, None)
            if event == "user_step" and old is not None:
                old.update(did=r["label"], same=_same(old["data"], r["data"], bool(r.get("edited"))))
            elif old is not None and (event != "would_answer" or old["stop"] == r["stop"]):
                log.remove(old)      # judged again before the user did anything
        if event == "would_answer":
            waiting[tid] = e = {"ts": r["ts"], "task": tid, "title": r.get("title") or "", "guess": r["label"],
                                "data": r["data"], "stop": r["stop"], "did": None, "same": None}
            log.append(e)
    done = [e for e in log if e["did"] is not None]
    current = [e for e in waiting.values() if _still_there(e)]
    shown = [e for e in log if e["did"] is not None or e in current]
    return {"same": sum(e["same"] is True for e in done), "different": sum(e["same"] is False for e in done),
            "unclear": sum(e["same"] is None for e in done), "open": len(current), "void": len(log) - len(shown),
            "left": len({(r["task"], r.get("stop")) for r in rows if r.get("event") == "left_to_user"}),
            "log": [{k: v for k, v in e.items() if k not in ("data", "stop")} for e in shown[-20:][::-1]]}
