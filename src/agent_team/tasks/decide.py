"""Lead autopilot, third part, TRIAL ONLY — what it would have answered
(docs/TASKS-V2.md). Nothing in this module changes a task.

For a stopped task the lead may name one of the buttons the user has
(``choices``). The web app checks what must stay the user's (``refusals``) and
records the prediction; the user's next step in that task is recorded beside it
(``user_step``). ``status`` compares the two. It runs the same with the
autopilot's switch on or off: there is no code that would act on it.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from . import agent_roles, autoclose, mirror

# Buttons that only let the work go on. Skipping, ticking off, closing,
# stopping and shelving a task give something up and are not predicted.
KINDS = ("opt", "own", "next", "retry", "resume", "replan", "replannote", "apply")
TOUCHES = {"money": "echtes Geld", "live_data": "Live-Daten", "delete": "Löschen", "legal": "Rechtstexte",
           "rollout": "Rollout"}
# A net under the lead's own "touches": the words of the question and the answer.
_WORDS = (
    ("Löschen", r"lösch|\bdelete|\bdrop\b|truncat|verwerf|wegwerf"),
    ("echtes Geld", r"echtgeld|real.?money|live-strategy|\border(s)?\b.*\b(kauf|verkauf)"),
    ("Rollout", r"deploy|ausroll|rollout|\brelease|neu ?start\w* (der|des|von) \w*(bot|dienst|container)"),
    ("Live-Daten", r"live-?(db|daten)|\bprod(uktiv\w*)?\b|(in|auf) (der|die) (echte\w* )?datenbank|\bbackfill|\bUPDATE\b.*\bSET\b"),
    ("Rechtstexte", r"rechtstext|datenschutz|impressum|\bAGB\b|lizenz|juris"),
    ("Zugangsdaten", r"passwor|secret|\btoken\b|zugangsdaten|anmeldecode|api.?key"),
    ("Veröffentlichen", r"\bpush|github|veröffentlich"),
)
LABELS = {"next": "Nächste Stufe starten", "retry": "Stufe erneut versuchen", "resume": "Weitermachen",
          "replan": "Neu planen", "replannote": "Neu planen mit Hinweis", "apply": "Ergebnis übernehmen (ohne Deploy)",
          "own": "Eigene Antwort", "skip": "Stufe überspringen", "stop": "Task stoppen", "done": "Als erledigt abhaken",
          "close": "Schließen", "park": "Ins Backlog"}


def _kind(data: str) -> str:
    return str(data).split(":", 1)[0]


def _waiting(task: dict, stages: list[dict]) -> Optional[dict]:
    """The stage the user's step is about: the asking one, else the next, else the last."""
    return (next((s for s in stages if s["status"] == "awaiting_input"), None)
            or next((s for s in stages if s["status"] == "failed"), None)
            or (next((s for s in stages if s["status"] == "pending"), None) if task["status"] == "plan_ready" else None)
            or next((s for s in reversed(stages) if s["status"] not in ("pending", "skipped")), None))


def always_yours(task: dict, stages: list[dict]) -> str:
    """Why no answer to this stop is predicted at all ("" = may be)."""
    if live := autoclose._repo_refusals(task):
        return live[0]
    s = _waiting(task, stages)
    if s is not None and s["role"] in agent_roles.CONFIRM_ROLES:
        return "Rollout"
    if task.get("user_paused_at"):
        return "von dir pausiert"
    return ""


def choices(task: dict, stages: list[dict]) -> list[dict]:
    """The buttons the lead may name: {data, label} with the options uncut."""
    if always_yours(task, stages):
        return []
    asking = next((s for s in stages if s["status"] == "awaiting_input"), None)
    opts = [str(o) for o in (asking or {}).get("options") or []]
    out = []
    for a in mirror.available_actions(task, stages):
        kind = _kind(a["data"])
        if kind in KINDS:
            out.append({"data": a["data"], "label": opts[int(a["data"].rsplit(":", 1)[1])] if kind == "opt" else a["label"]})
    return out


def questions(stages: list[dict]) -> str:
    asking = next((s for s in stages if s["status"] == "awaiting_input"), None)
    return "\n".join(str(q) for q in (asking or {}).get("questions") or [])[:4000]


def refusals(task: dict, stages: list[dict], data: str, text: str, touches: Any) -> list[str]:
    """Why the lead's prediction stays the user's decision anyway."""
    if why := always_yours(task, stages):
        return [why]
    pick = next((c for c in choices(task, stages) if c["data"] == data), None)
    if pick is None:
        return ["diese Antwort gibt es hier nicht (mehr)"]
    if _kind(data) in ("own", "replannote") and not text.strip():
        return ["die Antwort hat keinen Text"]
    if not isinstance(touches, list) or any(t not in TOUCHES for t in touches):
        return ["unklar, was die Antwort berührt"]
    hit = {TOUCHES[t] for t in touches}
    # The other buttons' labels are ours ("ohne Deploy"), an option is the stage's.
    words = "\n".join((task["title"], questions(stages), pick["label"] if _kind(data) == "opt" else "", text))
    hit |= {name for name, rx in _WORDS if re.search(rx, words, re.I)}
    return [f"betrifft: {', '.join(sorted(hit))}"] if hit else []


def predict(task: dict, stages: list[dict], data: str, text: str, why: str, touches: Any) -> str:
    """Record the prediction (or that it was not one to make); the card's line."""
    no = refusals(task, stages, data, text, touches)
    if no:
        autoclose.record("left_to_user", task=task["id"], stop=task.get("updated_at"), reasons=no)
        return "Autopilot hätte das dir überlassen, weil: " + "; ".join(no)
    label = next(c["label"] for c in choices(task, stages) if c["data"] == data)
    text = text.strip() if _kind(data) in ("own", "replannote") else ""
    said = f"{label}: {text}" if text else label
    autoclose.record("would_answer", task=task["id"], title=task["title"], stop=task.get("updated_at"), data=data,
                     label=said[:600], why=why)
    return f"Autopilot hätte geantwortet: „{said}“, weil: {why}"


# ---- what the user did ---------------------------------------------------------

def _open_prediction(rows: list[dict], task_id: int) -> Optional[dict]:
    """The last prediction for the task that no step answered yet."""
    for r in reversed(rows):
        if r.get("task") == task_id:
            if r.get("event") == "user_step":
                return None
            if r.get("event") == "would_answer":
                return r
    return None


def user_step(task_id: int, data: str, label: str = "", agent: bool = False) -> None:
    """The next step in a task with an open prediction. ``agent``: a chat agent
    passed the user's words on. Never lets the step itself fail."""
    try:
        if _open_prediction(autoclose.audit(), task_id) is not None:
            autoclose.record("user_step", task=task_id, data=data, label=(label or LABELS.get(_kind(data), data))[:600],
                             agent=agent)
    except Exception:  # noqa: BLE001 — a note about the user's tap, not the tap
        pass


def _same(guess: str, did: str, agent: bool) -> Optional[bool]:
    """Would it have been the same? None = two texts, only the user can tell."""
    a, b = _kind(guess), _kind(did)
    if {a, b} <= {"replan", "replannote"}:
        return True if a == b == "replan" else None
    if "own" in (a, b) and {a, b} <= {"own", "opt"}:
        return None
    if a != b:
        return None if agent else False
    return guess == did


def status(rows: list[dict]) -> dict:
    """{same, different, unclear, open, left, log}: every prediction next to the
    user's first step after it."""
    log: list[dict] = []
    waiting: dict[int, dict] = {}
    for r in rows:
        if r.get("event") == "would_answer":
            if (old := waiting.get(r["task"])) is not None and old in log:
                log.remove(old)      # judged again before the user did anything
            waiting[r["task"]] = e = {"ts": r["ts"], "task": r["task"], "title": r.get("title") or "",
                                      "guess": r["label"], "data": r["data"], "did": None, "same": None}
            log.append(e)
        elif r.get("event") == "user_step" and (e := waiting.pop(r.get("task"), None)) is not None:
            e.update(did=r["label"], same=_same(e["data"], r["data"], bool(r.get("agent"))))
    done = [e for e in log if e["did"] is not None]
    return {"same": sum(e["same"] is True for e in done), "different": sum(e["same"] is False for e in done),
            "unclear": sum(e["same"] is None for e in done), "open": len(log) - len(done),
            "left": len({(r["task"], r.get("stop")) for r in rows if r.get("event") == "left_to_user"}),
            "log": [{k: v for k, v in e.items() if k != "data"} for e in log[-20:][::-1]]}
