"""Lead autopilot, second half — measures again when a test run was cut off
(docs/TASKS-V2.md). Same switch and record as ``autoclose.py``.

The worker's gates tell red tests from a run without a verdict (time limit,
memory, docker) and repeat the latter once after five minutes. When that brings
nothing either, the task waits for the user, whose answer is always the same:
again, once the machine has room. Three such places, each recognised from what
the gates stored, never from an agent's words:

- ``measure``  a stage that is done except for its test run: only the tests run
- ``limit``    stopped because the same suite reached its time limit twice: the
               stage runs again
- ``apply``    "Übernehmen" refused without a verdict. Only the user's own tap
               is repeated, and only while nothing happened in the task since

Red tests are never repeated, nor is a release stage: it would deploy. The web
app does all of this itself; no agent and no route takes part.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Optional

from .. import projects, triggers
from . import agent_roles, autoclose, mirror, stage_result
from . import db as tasks_db

log = logging.getLogger("agent_team.retests")

TRIES = 2
WAIT_S = (1800.0, 7200.0)   # after the cut-off run, before the 1st / 2nd try
RUNNING_S = 3 * 3600.0      # a repeated "Übernehmen" counts as running for so long at most
GIVE_UP_S = 12 * 3600.0     # no room for so long: the user's card after all
MAX_LOAD = 1.25             # load average (5 min) per CPU
MIN_FREE = 0.15             # share of the memory that is available

WHAT = {"measure": "Die Tests von Stufe {seq} laufen noch einmal, der Agent nicht.",
        "limit": "Stufe {seq} läuft noch einmal und misst danach neu.",
        "apply": "Dein „Übernehmen“ läuft noch einmal, mit neuer Messung."}


def room(meminfo: Path = Path("/proc/meminfo")) -> bool:
    """Has the machine room for a test run? Unknown = no."""
    try:
        mem = {k: int(v.split()[0]) for k, v in (x.split(":", 1) for x in meminfo.read_text().splitlines() if ":" in x)}
        return (os.getloadavg()[1] <= MAX_LOAD * (os.cpu_count() or 1)
                and mem["MemAvailable"] >= MIN_FREE * mem["MemTotal"])
    except (OSError, ValueError, KeyError, IndexError):
        return False


def _trigger(task_id: int) -> Path:
    return triggers.web_dir(projects.current()) / "worktrees" / f"{task_id}.apply"


def _last(task_id: int, event: str) -> dict:
    return next((r for r in reversed(autoclose.audit()) if r.get("event") == event and r.get("task") == task_id), {})


def _apply_cut_off(task: dict, events: list[dict]) -> Optional[dict]:
    tid = task["id"]
    st = mirror.worktree_state(tid)
    failed = st.get("apply_failed") if isinstance(st, dict) else None
    at = autoclose._when(failed.get("at")) if isinstance(failed, dict) else None
    if at is None or failed.get("kind") != "unmeasured" or not st.get("pending"):
        return None
    if _trigger(tid).exists():
        return None
    tap = _last(tid, "apply_tap").get("ts")
    changed = autoclose._when(task.get("updated_at"))
    # at has no fractions of a second
    if tap is None or tap > at + 1 or changed is None or changed > tap:
        return None
    # The tap was for the branch as it was then: a turn in the chat may have changed it.
    if any((autoclose._when(e.get("ts")) or at) > tap and (e.get("type") == "user" or autoclose._starts_turn(e))
           for e in events):
        return None
    return {"kind": "apply", "spot": f"apply:{tap}", "at": at, "seq": None}


def _users_turn_taken(task_id: int, c: dict, events: list[dict]) -> bool:
    """A stage may run again only while the user left the stop alone: no word
    in the chat, no "Übernehmen" since, and nobody works on the branch."""
    st = mirror.worktree_state(task_id) or {}
    return (c["at"] is None or bool(autoclose.working(events)) or _trigger(task_id).exists()
            or float(_last(task_id, "apply_tap").get("ts") or 0) > c["at"]
            or (autoclose._when(st.get("applied_at")) or 0) > c["at"]
            or any(e.get("type") == "user" and (autoclose._when(e.get("ts")) or c["at"] + 1) > c["at"] for e in events))


def cut_off(task: dict, stages: list[dict]) -> Optional[dict]:
    """Where this task waits only for a repeated test run, else None."""
    from ..chat import log as chatlog  # late: the chat package imports this one's
    channel = projects.task_channel_id(projects.current().id, task["id"])
    # An archived chat: the user is done with the task.
    if task.get("user_paused_at") or task.get("paused_reason") or chatlog.archived(channel):
        return None
    if task["status"] in ("done", "plan_ready"):
        return _apply_cut_off(task, list(chatlog.iter_tail(channel)))
    c = _stage_cut_off(task, stages)
    return None if c is None or _users_turn_taken(task["id"], c, list(chatlog.iter_tail(channel))) else c


def _stage_cut_off(task: dict, stages: list[dict]) -> Optional[dict]:
    status = task["status"]
    if status == "awaiting_input":
        s = next((s for s in stages if s["status"] == "awaiting_input"), None)
        if s and s["role"] not in agent_roles.CONFIRM_ROLES and s.get("options") == [stage_result.RETEST_OPTION]:
            return {"kind": "measure", "spot": f"stage:{s['seq']}", "at": autoclose._when(s.get("updated_at")),
                    "seq": s["seq"], "attempt": s["attempt"]}
    if status == "blocked":
        ids = (task.get("stop_reason") or "").partition(tasks_db.STUCK_REASON)[2]
        s = next((s for s in reversed(stages) if s["status"] not in ("pending", "skipped")), None)
        if (ids and all(x.strip().startswith(tasks_db.LIMIT_FINDING) for x in ids.split(",")) and s
                and s["role"] not in agent_roles.CONFIRM_ROLES and tasks_db.stage_retryable(status, s, stages)
                # red tests or a finding beside the time limit: not only the machine's fault
                and not any(isinstance(f, dict) and not f.get("resolved")
                            and str(f.get("severity") or "").lower() in ("high", "critical")
                            and not str(f.get("id")).startswith(tasks_db.LIMIT_FINDING) for f in s.get("findings") or [])):
            return {"kind": "limit", "spot": f"stage:{s['seq']}", "at": autoclose._when(task.get("updated_at")),
                    "seq": s["seq"]}
    return None


def _tries(task_id: int, spot: str) -> int:
    return sum(1 for r in autoclose.audit()
               if r.get("event") == "retest" and r.get("task") == task_id and r.get("spot") == spot)


def _open(task: dict, stages: list[dict], now: float) -> Optional[dict]:
    """The place to try again, with its try number; None = the user's turn."""
    c = cut_off(task, stages)
    if c is None or c["at"] is None or now - c["at"] > GIVE_UP_S:
        return None
    if c["kind"] == "limit" and task.get("red_lines_open"):
        return None     # it starts the agent again: the user first
    n = _tries(task["id"], c["spot"])
    return {**c, "n": n + 1} if n < TRIES else None


def pending(task: dict, stages: list[dict], now: Optional[float] = None) -> bool:
    """The autopilot will measure again by itself, or its repeated
    "Übernehmen" is running: no card for the user yet."""
    now = time.time() if now is None else now
    if not autoclose.load_config()["on"]:
        return False
    if _open(task, stages, now) is not None:
        return True
    last = _last(task["id"], "retest")
    if last.get("kind") != "apply" or now - float(last["ts"]) > RUNNING_S:
        return False
    st = mirror.worktree_state(task["id"]) or {}
    return bool(st.get("pending")) and (_trigger(task["id"]).exists() or not st.get("apply_failed"))


def _go(task: dict, c: dict) -> bool:
    tid = task["id"]
    if c["kind"] == "measure":
        return tasks_db.answer_stage(tid, c["seq"], f"Autopilot (kein Klick des Users): {stage_result.RETEST_OPTION}",
                                     expect_attempt=c["attempt"]) is not None
    if c["kind"] == "limit":
        return tasks_db.retry_stage(tid, c["seq"]) is not None
    triggers.request(_trigger(tid))
    return True


def tick(now: Optional[float] = None) -> list[int]:
    """One round for the current project: at most one task, the machine's
    room is only known again after that one runs."""
    now = time.time() if now is None else now
    lead = projects.lead_channel(projects.current().id)
    if lead is None or not autoclose.load_config()["on"]:
        return []
    for row in [*tasks_db.list_tasks(), *tasks_db.list_tasks(status="done")]:
        if row.get("mode") != "pipeline":
            continue
        tid, stages = row["id"], tasks_db.list_stages(row["id"])
        c = _open(row, stages, now)
        if c is None or now - c["at"] < WAIT_S[c["n"] - 1]:
            continue
        if c["kind"] == "limit" and not tasks_db.budget_gate()[0]:
            continue   # the only kind that starts an agent
        if not room():
            return []
        text = (f"Der Testlauf brachte kein Ergebnis (Zeitlimit, Speicher oder Abbruch). Das ist kein roter Test. "
                f"{WHAT[c['kind']].format(seq=c['seq'])} Versuch {c['n']} von {TRIES}, danach bist du dran.")
        # The record first, as with closing: nothing runs that the lead chat does not show.
        if not mirror._post(lead.id, "alert", {"title": f"Tests neu gestartet: #{tid} {row['title']}"[:200],
                                               "text": text, "source": "autopilot", "level": "info"}):
            return []
        autoclose.record("retest", task=tid, title=row["title"], spot=c["spot"], kind=c["kind"], n=c["n"])
        try:
            # Posting took a moment: look again before anything runs.
            row, stages = tasks_db.get_task(tid), tasks_db.list_stages(tid)
            again = cut_off(row, stages) if row and autoclose.load_config()["on"] else None
            ok = again is not None and (again["spot"], again["at"]) == (c["spot"], c["at"]) and _go(row, c)
        except (tasks_db.TransitionError, OSError) as e:
            log.warning("retest of #%s: %s", tid, e)
            ok = False
        if not ok:
            mirror._post(lead.id, "alert", {"title": f"Doch nicht neu gestartet: #{tid}", "source": "lead",
                                            "text": "Der Task hat sich inzwischen geändert."})
            return []
        log.info("retest #%s (%s, try %s)", tid, c["kind"], c["n"])
        return [tid]
    return []
