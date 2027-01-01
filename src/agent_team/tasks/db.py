"""SQLite-backed task store — one database per project.

The store lives in the current project's
data dir (``<data>/projects/<id>/tasks.db`` + ``sessions/``), and the plan
rules (e.g. backtest-engineer -> auditor, end with a reviewer) come from the project's team.yaml (``agent_roles.FOLLOW_UP``
/ ``agent_roles.FINAL``).

Workers reach this store over HTTP (``base/tasks_api.py``) — the
FastAPI backend is the single writer.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional
from zoneinfo import ZoneInfo

from .. import projects
from .. import complexity as cx_mod
from . import agent_roles, answers, red_lines, service_lock, stage_result

BERLIN = ZoneInfo("Europe/Berlin")

# Pipeline-mode statuses (mode='pipeline' tasks only — see the pipeline
# section at the bottom of this module):
#   planning       orchestrator run in flight (busy)
#   plan_ready     pipeline idle with a plan: user can edit the pending
#                  stages / limits and run the next stage (also the paused
#                  state between stages when autopilot is off or
#                  refuses the next stage)
#   running        one stage in flight (busy)
#   awaiting_input a stage asked a question; answer resumes it
#   blocked        stop rule tripped (rounds/stages/budget/repeat finding/
#                  user stop); stop_reason says why; Resume -> plan_ready
PIPELINE_STATUS = {"planning", "plan_ready", "running", "awaiting_input", "blocked"}
VALID_STATUS = {
    "new", "refining", "refined", "done", "failed", "limit_reached", "backlog", "closed",
} | PIPELINE_STATUS
# limit_reached behaves like 'failed' for user actions (edit + retry allowed)
# but keeps refined_spec / pending_reply / session_id intact so a retry after
# the Anthropic monthly limit resets can resume the same chat turn.
# backlog is a parked state ("later"): out of the active list, never claimed
# by the worker, but kept (with spec/history) until restored or deleted.
# Editable so the user can refine the wording while it sits parked.
# closed = will not be done (merged into another task, obsolete, duplicate,
# solved elsewhere); kept for reference with lead_note saying why, reopenable.
EDITABLE_STATUS = {
    "new", "refined", "failed", "limit_reached", "backlog",
    "plan_ready", "awaiting_input", "blocked",
}
BUSY_STATUS = {"refining", "planning", "running"}
VALID_PRIO = {1, 2, 3}  # 1 = high, 2 = normal, 3 = low

STAGE_STATUS = {"pending", "running", "awaiting_input", "done", "failed", "skipped"}
# Two levels (Tasks v2, docs/TASKS-V2.md):
#   off        every stage waits for the user's click ("Jede Stufe bestätigen")
#   full-bots  runs through until a gate ("Läuft bis zur Freigabe"): question,
#              fail -> blocked, budget, wait period, confirm role (deploy).
#              Implement stages on live-bot repos run hands-off (worker:
#              pipeline.is_hands_off — no commits, no running containers).
# The former 'advise' / 'full' are migrated to 'full-bots' (_ensure_db).
AUTOPILOT_LEVELS = ("off", "full-bots")
DEFAULT_AUTOPILOT = os.environ.get("TASKS_DEFAULT_AUTOPILOT", "full-bots").strip().lower()
# Defaults for plans that don't state limits (and what /roles advertises).
# Generous on purpose: the account runs on a subscription, and the hard
# brakes are the gate rules, not these counters. Override per container
# via env, per task in the plan editor.
DEFAULT_MAX_ROUNDS = int(os.environ.get("TASKS_DEFAULT_MAX_ROUNDS", "5"))
DEFAULT_MAX_STAGES = int(os.environ.get("TASKS_DEFAULT_MAX_STAGES", "20"))

# Per-task agent event streams: refine.jsonl / execute.jsonl (simple mode),
# plan.jsonl (orchestrator runs) and stage_<seq>.jsonl (one per stage).
STREAM_KIND_RE = re.compile(r"^(refine|execute|plan|stage_\d+)$")


def is_stream_kind(kind: Optional[str]) -> bool:
    return bool(kind) and STREAM_KIND_RE.match(kind) is not None


# tasks.origin: the task grew out of what strangers wrote (a feedback form, public
# reviews). The autopilot never starts one (autostart.py), and no route changes it.
OUTSIDE = "outside"
_FOLLOW_UP_OF = re.compile(r"\(Folge-Task von #(\d{1,15}),")   # the lead's mark in the details


class TransitionError(Exception):
    """A state transition was refused for a reason worth telling the user
    (mapped to HTTP 409 by the router). Plain ``None`` returns stay the
    convention for 'not found / wrong status'."""


class UserOnlyError(TransitionError):
    """Refused because only the user's own click may do it (HTTP 403)."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    prio INTEGER NOT NULL DEFAULT 2,
    repos_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'new',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    refined_spec TEXT,
    execute_summary TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_updated_at ON tasks(updated_at);
CREATE TABLE IF NOT EXISTS task_stages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    attempt INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    session_id TEXT,
    session_backend TEXT,
    output TEXT,
    verdict TEXT,
    summary TEXT,
    findings_json TEXT,
    questions_json TEXT,
    pending_answer TEXT,
    cost_usd REAL NOT NULL DEFAULT 0,
    metered INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER,
    num_turns INTEGER,
    tokens INTEGER,
    wait_until TEXT,
    wait_count INTEGER NOT NULL DEFAULT 0,
    session_attempt INTEGER,
    session_cuts INTEGER NOT NULL DEFAULT 0,
    ask_json TEXT,
    released_by TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(task_id, seq)
);
"""

_ensured: set[Path] = set()


def tasks_dir() -> Path:
    return projects.current().data_dir


def db_path() -> Path:
    return tasks_dir() / "tasks.db"


def sessions_root() -> Path:
    return tasks_dir() / "sessions"


def _now() -> str:
    return datetime.now(BERLIN).isoformat(timespec="seconds")


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = _ensure_db()
    cx = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    cx.row_factory = sqlite3.Row
    cx.execute("PRAGMA journal_mode=DELETE")
    cx.execute("PRAGMA synchronous=NORMAL")
    try:
        yield cx
    finally:
        cx.close()


def _ensure_db() -> Path:
    path = db_path()
    if path in _ensured:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    try:
        cx.executescript(SCHEMA)
        # Additive migrations — safe to run on every cold start since
        # ALTER TABLE ADD COLUMN is idempotent when guarded by a
        # PRAGMA table_info check.
        cols = {r[1] for r in cx.execute("PRAGMA table_info(tasks)").fetchall()}
        if "session_id" not in cols:
            cx.execute("ALTER TABLE tasks ADD COLUMN session_id TEXT")
        if "pending_reply" not in cols:
            cx.execute("ALTER TABLE tasks ADD COLUMN pending_reply TEXT")
        if "last_busy_kind" not in cols:
            # Records which agent kind ('refine' or 'execute') was running
            # when a limit_reached / failed status was set, so the Retry
            # button can dispatch back to the correct endpoint instead of
            # always defaulting to refine.
            cx.execute("ALTER TABLE tasks ADD COLUMN last_busy_kind TEXT")
        if "refine_model" not in cols:
            # Per-task model override. NULL means "fall back to the
            # worker's WORKER_REFINE_MODEL env var". Set from the Tasks UI.
            cx.execute("ALTER TABLE tasks ADD COLUMN refine_model TEXT")
        if "execute_model" not in cols:
            cx.execute("ALTER TABLE tasks ADD COLUMN execute_model TEXT")
        if "session_backend" not in cols:
            # Which agent backend ('claude' or 'codex') produced session_id.
            # A Codex thread_id cannot be resumed by the Claude SDK and vice
            # versa, so the worker compares this against the backend it
            # resolved for the current run and starts a fresh turn on a
            # mismatch. NULL = pre-migration row of unknown provenance.
            cx.execute("ALTER TABLE tasks ADD COLUMN session_backend TEXT")
        # Pipeline mode (multi-stage role agents). All additive; simple-mode
        # rows keep mode='simple' and never touch the other columns.
        if "mode" not in cols:
            cx.execute("ALTER TABLE tasks ADD COLUMN mode TEXT NOT NULL DEFAULT 'simple'")
        if "plan_json" not in cols:
            # {exit_criteria[], max_rounds, max_stages, rationale} — the
            # stages themselves live in task_stages.
            cx.execute("ALTER TABLE tasks ADD COLUMN plan_json TEXT")
        if "autopilot" not in cols:
            cx.execute("ALTER TABLE tasks ADD COLUMN autopilot TEXT NOT NULL DEFAULT 'off'")
        if "round_count" not in cols:
            cx.execute("ALTER TABLE tasks ADD COLUMN round_count INTEGER NOT NULL DEFAULT 0")
        if "budget_usd" not in cols:
            cx.execute("ALTER TABLE tasks ADD COLUMN budget_usd REAL")
        if "stop_reason" not in cols:
            cx.execute("ALTER TABLE tasks ADD COLUMN stop_reason TEXT")
        if "plan_model" not in cols:
            # Per-task model for the orchestrator (plan / re-plan runs), set
            # from the Tasks UI like refine_model / execute_model. NULL =
            # worker env WORKER_ORCHESTRATOR_MODEL, else the role default.
            cx.execute("ALTER TABLE tasks ADD COLUMN plan_model TEXT")
        if "paused_reason" not in cols:
            # agent-team budget pacer: why autopilot parked this task at
            # plan_ready instead of starting the next stage (NULL = not
            # paused). The web app's resume loop starts it once budget is free.
            cx.execute("ALTER TABLE tasks ADD COLUMN paused_reason TEXT")
        if "user_paused_at" not in cols:
            # Set by the user's "pause containers" button: the worker starts no
            # refine / plan / stage run for the task until it is cleared. Kept
            # apart from paused_reason, which the budget pacer's resume loop
            # clears on its own.
            cx.execute("ALTER TABLE tasks ADD COLUMN user_paused_at TEXT")
        scols = {r[1] for r in cx.execute("PRAGMA table_info(task_stages)").fetchall()}
        if scols and "tokens" not in scols:
            # input+output tokens of the stage's agent run(s), summed from the
            # `result` events' usage. Codex gives no $ figure unless a price
            # table is configured, so tokens are its primary cost signal.
            cx.execute("ALTER TABLE task_stages ADD COLUMN tokens INTEGER")
        if scols and "options_json" not in scols:
            # needs_input: tap-able answers the stage offered (Tasks v2 chat).
            cx.execute("ALTER TABLE task_stages ADD COLUMN options_json TEXT")
        if scols and "wait_until" not in scols:
            # Verdict `wait`: the stage parked itself until this time (status
            # awaiting_input); wait_count = waits in a row without the user.
            cx.execute("ALTER TABLE task_stages ADD COLUMN wait_until TEXT")
            cx.execute("ALTER TABLE task_stages ADD COLUMN wait_count INTEGER NOT NULL DEFAULT 0")
        if "session_attempt" not in {r[1] for r in cx.execute("PRAGMA table_info(task_stages)")}:
            # session_attempt = the attempt session_id belongs to (a retry keeps
            # the old id); session_cuts = how often that attempt began again
            # because its run was cut off (worker restart).
            cx.execute("ALTER TABLE task_stages ADD COLUMN session_attempt INTEGER")
            cx.execute("ALTER TABLE task_stages ADD COLUMN session_cuts INTEGER NOT NULL DEFAULT 0")
            # Stages running during this update can go on in their session, too.
            cx.execute("UPDATE task_stages SET session_attempt=attempt WHERE status='running' AND session_id IS NOT NULL")
        if scols and "ask_json" not in scols:
            # What explains the question of an awaiting stage (_ask_json).
            cx.execute("ALTER TABLE task_stages ADD COLUMN ask_json TEXT")
        if scols and "released_by" not in scols:
            # 'autopilot' = a release nobody tapped (tasks/autorelease.py): the
            # worker watches it and puts the old images back when it fails.
            cx.execute("ALTER TABLE task_stages ADD COLUMN released_by TEXT")
        if scols and "unlocked_json" not in scols:
            # Locked services the user has opened for this release stage (service_lock.py).
            cx.execute("ALTER TABLE task_stages ADD COLUMN unlocked_json TEXT")
        if "self_started" not in cols:
            # Started by the lead's autopilot (autostart.py), not by a tap:
            # no implement stage in a live repo without a click.
            cx.execute("ALTER TABLE tasks ADD COLUMN self_started INTEGER NOT NULL DEFAULT 0")
        if "origin" not in cols:
            # NULL or OUTSIDE; set when the task is made, never changed.
            cx.execute("ALTER TABLE tasks ADD COLUMN origin TEXT")
        if "caused_by" not in cols:
            # The earlier task whose change brought this error in (weekly report).
            cx.execute("ALTER TABLE tasks ADD COLUMN caused_by INTEGER")
        if "proposed_at" not in cols:
            # Tasks v2 lead: when the lead recommended the task for start
            # ("Zur Freigabe") and why (lead_note; also the park reason).
            cx.execute("ALTER TABLE tasks ADD COLUMN proposed_at TEXT")
            cx.execute("ALTER TABLE tasks ADD COLUMN lead_note TEXT")
        if "user_summary" not in cols:
            cx.execute("ALTER TABLE tasks ADD COLUMN user_summary TEXT")
        if "user_summary_open_json" not in cols:
            # What the task chat's summary names as open, as lists plus when it
            # was saved (tasks/autoclose.py); NULL = it did not say.
            cx.execute("ALTER TABLE tasks ADD COLUMN user_summary_open_json TEXT")
        if "complexity" not in cols:
            # low/medium/high -> model per role tier (complexity.py); note =
            # who estimated it and why; by = 'user' once the user chose.
            cx.execute("ALTER TABLE tasks ADD COLUMN complexity TEXT")
            cx.execute("ALTER TABLE tasks ADD COLUMN complexity_note TEXT")
            cx.execute("ALTER TABLE tasks ADD COLUMN complexity_by TEXT")
        # Tasks v2: no simple-mode execute any more; two autopilot levels.
        cx.execute("UPDATE tasks SET status='failed', error='Execute entfällt (Tasks v2) — "
                   "bitte als Pipeline starten' WHERE status='executing'")
        cx.execute("UPDATE tasks SET autopilot='full-bots' WHERE autopilot IN ('advise','full')")
        # Merged tasks used to sit in the backlog ("later"); they are closed.
        cx.execute("UPDATE tasks SET status='closed' WHERE status='backlog' AND lead_note LIKE 'Zusammengelegt in #%'")
        _explain_old_waits(cx)
    finally:
        cx.close()
    _ensured.add(path)
    return path


def _plan_from_json(raw: Optional[str]) -> dict:
    """plan_json with defaults filled in, for the UI and the gate logic."""
    plan: dict = {}
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                plan = loaded
        except Exception:
            plan = {}
    crit = plan.get("exit_criteria")
    nr = plan.get("new_repo")
    new_repo = nr if isinstance(nr, dict) and str(nr.get("name") or "").strip() else None
    return {
        "exit_criteria": [str(c) for c in crit] if isinstance(crit, list) else [],
        "max_rounds": int(plan.get("max_rounds") or DEFAULT_MAX_ROUNDS),
        "max_stages": int(plan.get("max_stages") or DEFAULT_MAX_STAGES),
        "rationale": str(plan.get("rationale") or ""),
        # Orchestrator's proposal for a brand-new sub-repo (name/based_on/
        # reason) when nothing existing fits; the implement stages scaffold it.
        "new_repo": new_repo,
        # Steps no stage can do and the user does (stage_result.user_steps).
        "user_steps": [str(x) for x in plan["user_steps"]] if isinstance(plan.get("user_steps"), list) else [],
        # red_lines.py: what the plan touches (None = planned before it was
        # asked) and what of it the user has let through with a click.
        "touches": plan["touches"] if isinstance(plan.get("touches"), list) else None,
        "touches_ok": plan["touches_ok"] if isinstance(plan.get("touches_ok"), list) else [],
        # click_rules.py: what the change contains so far ({line: [text]}) and
        # what the advisor has already spoken about (lines and texts).
        "found": plan["found"] if isinstance(plan.get("found"), dict) else {},
        "advised": plan["advised"] if isinstance(plan.get("advised"), list) else [],
        # click_rules.wording: the change as it is, and the one for which the
        # advisor let the legal texts through (red_lines.text_confirmed), as a
        # rewording or (``favour``) because it only helps the users.
        "wording": str(plan.get("wording") or ""),
        "wording_ok": str(plan.get("wording_ok") or ""),
        "favour": plan.get("favour") is True,
        # click_rules.change: the last one the checker saw, and the one of
        # which it confirmed that it deletes the right data alone (_checkup).
        "erase_seen": str(plan.get("erase_seen") or ""),
        "erase_ok": str(plan.get("erase_ok") or ""),
    }


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["repos"] = json.loads(d.pop("repos_json") or "[]")
    d["plan"] = _plan_from_json(d.get("plan_json"))
    d["red_lines_open"] = red_lines.open_in(d)
    d["red_lines_text"] = red_lines.reason(d)
    d["change_contains"] = red_lines.contains(d)
    raw = d.pop("user_summary_open_json", None)
    d["user_summary_open"] = json.loads(raw) if raw else None
    return d


def follow_ups(task_id: int) -> list[dict]:
    """Tasks the lead created from this one, whatever their status."""
    with _connect() as cx:
        return [_row_to_dict(r) for r in cx.execute(
            "SELECT * FROM tasks WHERE instr(details, ?) > 0 ORDER BY id",
            (f"(Folge-Task von #{int(task_id)},",)).fetchall()]


def list_tasks(status: Optional[str] = None) -> list[dict]:
    sql = "SELECT * FROM tasks"
    args: tuple = ()
    if status:
        sql += " WHERE status = ?"
        args = (status,)
    else:
        # Default (active) list hides parked backlog, done and closed tasks —
        # each gets its own tab in the UI. Fetch them explicitly by status.
        sql += " WHERE status NOT IN ('backlog','done','closed')"
    # Active tasks (anything but done/failed) first, then by priority, then most recent first.
    sql += " ORDER BY (status IN ('done','failed')) ASC, prio ASC, updated_at DESC"
    with _connect() as cx:
        return [_row_to_dict(r) for r in cx.execute(sql, args).fetchall()]


def recent_done(days: int) -> list[dict]:
    """Done tasks touched in the last ``days`` days, newest first (board column)."""
    return recent_tasks(days, status="done")


def recent_tasks(days: int, status: Optional[str] = None) -> list[dict]:
    """Tasks (any status, or one) touched in the last ``days`` days, newest first."""
    cutoff = datetime.now(BERLIN) - timedelta(days=max(0, days))
    with _connect() as cx:
        if status:
            rows = cx.execute("SELECT * FROM tasks WHERE status = ? ORDER BY updated_at DESC", (status,)).fetchall()
        else:
            rows = cx.execute("SELECT * FROM tasks ORDER BY updated_at DESC").fetchall()
    out = []
    for r in rows:
        try:
            ts = datetime.fromisoformat(r["updated_at"])
        except (TypeError, ValueError):
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=BERLIN)
        if ts >= cutoff:
            out.append(_row_to_dict(r))
    return out


def status_counts() -> dict[str, int]:
    with _connect() as cx:
        return {r[0]: r[1] for r in cx.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status")}


def role_stats(since: str) -> list[dict]:
    """Per role, the stages that finished since ``since`` (ISO time): how many,
    verdicts, crashes, repeated attempts, cost and minutes — to see whether a
    role is too lenient, too strict or too expensive (weekly report)."""
    with _connect() as cx:
        rows = cx.execute(
            "SELECT role, COUNT(*), "
            "SUM(status='done' AND verdict='pass'), SUM(status='done' AND verdict='fail'), "
            "SUM(status='done' AND verdict='blocked'), SUM(status='failed'), SUM(attempt > 1), "
            "COALESCE(SUM(cost_usd), 0), COALESCE(SUM(duration_ms), 0) "
            "FROM task_stages WHERE status IN ('done', 'failed') AND finished_at >= ? "
            "GROUP BY role ORDER BY COUNT(*) DESC", (since,)).fetchall()
    return [{"role": r[0], "stages": r[1], "pass": r[2] or 0, "fail": r[3] or 0, "blocked": r[4] or 0,
             "crashed": r[5] or 0, "retried": r[6] or 0, "cost_usd": round(r[7], 2),
             "avg_min": round(r[8] / r[1] / 60000, 1) if r[1] else 0.0} for r in rows]


def releases(since: str) -> dict:
    """For the weekly report: the ``rollouts`` that ended since ``since`` (ISO
    time), who let each one go and how it ended, and the errors ``found`` since
    then that an earlier task had brought in."""
    roles = sorted(agent_roles.CONFIRM_ROLES)
    of = f"s.role IN ({','.join('?' * len(roles))}) AND s.status IN ('done', 'failed')"
    with _connect() as cx:
        rows = cx.execute(
            "SELECT s.task_id AS id, t.title, s.finished_at AS at, s.released_by='autopilot' AS itself, "
            f"s.status='done' AND s.verdict='pass' AS ok FROM task_stages s JOIN tasks t ON t.id=s.task_id "
            f"WHERE {of} AND s.finished_at >= ? ORDER BY s.finished_at", (*roles, since)).fetchall()
        found = cx.execute(
            "SELECT e.id, e.title, t.id AS by, t.title AS by_title, "
            f"(SELECT MAX(s.released_by='autopilot') FROM task_stages s WHERE s.task_id=t.id AND {of}) AS itself "
            "FROM tasks e JOIN tasks t ON t.id=e.caused_by WHERE e.created_at >= ? ORDER BY e.id", (*roles, since)).fetchall()
    return {"rollouts": [{**dict(r), "itself": bool(r["itself"]), "ok": bool(r["ok"])} for r in rows],
            "found": [{**dict(r), "itself": bool(r["itself"])} for r in found]}


def stage_progress(task_ids: list[int]) -> dict[int, dict]:
    """Per task: stages done / total (skipped not counted) and the current
    stage — the one running, waiting or failed, else the next pending one."""
    if not task_ids:
        return {}
    marks = ",".join("?" * len(task_ids))
    with _connect() as cx:
        rows = cx.execute(
            f"SELECT task_id, seq, role, status FROM task_stages WHERE task_id IN ({marks}) "
            "ORDER BY task_id, seq", tuple(task_ids)).fetchall()
    by: dict[int, list] = {}
    for r in rows:
        by.setdefault(r["task_id"], []).append(r)
    out = {}
    for tid, stages in by.items():
        live = [s for s in stages if s["status"] != "skipped"]
        if not live:
            continue
        cur = (next((s for s in live if s["status"] in ("running", "awaiting_input", "failed")), None)
               or next((s for s in live if s["status"] == "pending"), None))
        out[tid] = {
            "done": sum(1 for s in live if s["status"] == "done"),
            "total": len(live),
            "current": None if cur is None else {
                "seq": cur["seq"], "index": live.index(cur) + 1, "role": cur["role"], "status": cur["status"]},
        }
    return out


def get_task(task_id: int) -> Optional[dict]:
    with _connect() as cx:
        row = cx.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _row_to_dict(row) if row else None


def inherited_origin(origin: Optional[str], details: str, from_task: Optional[int]) -> Optional[str]:
    """``origin``, or that of the task this one grew out of (also when only the
    follow-up mark in the details names it)."""
    for source in {from_task, *map(int, _FOLLOW_UP_OF.findall(details or ""))} - {None}:
        origin = origin or (get_task(source) or {}).get("origin")
    return origin


def create_task(
    title: str,
    details: str,
    prio: int,
    repos: list[str],
    refine_model: Optional[str] = None,
    execute_model: Optional[str] = None,
    plan_model: Optional[str] = None,
    complexity: Optional[str] = None,
    complexity_note: Optional[str] = None,
    complexity_by: Optional[str] = None,
    origin: Optional[str] = None,
    from_task: Optional[int] = None,
    caused_by: Optional[int] = None,
) -> dict:
    """``from_task``: the task this one grew out of (``inherited_origin``).
    ``caused_by``: the one whose change brought the error in; one that does
    not exist is left out."""
    if prio not in VALID_PRIO:
        raise ValueError(f"invalid prio: {prio}")
    if origin not in (None, OUTSIDE):
        raise ValueError(f"invalid origin: {origin}")
    origin = inherited_origin(origin, details, from_task)
    level = cx_mod.normalize(complexity)
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "INSERT INTO tasks "
            "(title, details, prio, repos_json, status, created_at, updated_at, "
            " refine_model, execute_model, plan_model, complexity, complexity_note, complexity_by, origin, caused_by) "
            "VALUES (?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?, ?, ?, ?, (SELECT id FROM tasks WHERE id=?))",
            (title, details, prio, json.dumps(repos), now, now,
             refine_model or None, execute_model or None, plan_model or None,
             level, (complexity_note or None) if level else None, (complexity_by or None) if level else None, origin, caused_by),
        )
        task_id = cur.lastrowid
    result = get_task(task_id)
    assert result is not None
    return result


def update_task(task_id: int, **fields) -> Optional[dict]:
    """Update editable fields. Returns None if task missing or not editable."""
    allowed = {"title", "details", "prio", "repos", "refine_model", "execute_model", "plan_model"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"cannot update fields: {sorted(bad)}")
    if "prio" in fields and fields["prio"] not in VALID_PRIO:
        raise ValueError(f"invalid prio: {fields['prio']}")
    sets: list[str] = []
    args: list = []
    for k, v in fields.items():
        if k == "repos":
            sets.append("repos_json = ?")
            args.append(json.dumps(v))
        elif k in ("refine_model", "execute_model", "plan_model"):
            sets.append(f"{k} = ?")
            args.append((v or None) if isinstance(v, str) else v)
        else:
            sets.append(f"{k} = ?")
            args.append(v)
    sets.append("updated_at = ?")
    args.append(_now())
    args.append(task_id)
    placeholders = ",".join(f"'{s}'" for s in EDITABLE_STATUS)
    with _connect() as cx:
        cur = cx.execute(
            f"UPDATE tasks SET {', '.join(sets)} "
            f"WHERE id = ? AND status IN ({placeholders})",
            args,
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def delete_task(task_id: int) -> bool:
    """Delete a task unless it is currently being processed by the agent."""
    placeholders = ",".join(f"'{s}'" for s in BUSY_STATUS)
    with _connect() as cx:
        cur = cx.execute(
            f"DELETE FROM tasks WHERE id = ? AND status NOT IN ({placeholders})",
            (task_id,),
        )
        if cur.rowcount > 0:
            cx.execute("DELETE FROM task_stages WHERE task_id = ?", (task_id,))
        return cur.rowcount > 0


# ---- Status transitions used by the agent worker --------------------------
# The webapp flips a task into `refining` to request work;
# the project's worker picks it up, streams events into
# sessions/<id>/refine.jsonl, and on completion sets `refined` (+ spec) or

def request_refine(task_id: int) -> Optional[dict]:
    """Flip task to 'refining' if it is in a state where refine makes sense
    (new / refined / failed / limit_reached). For a fresh refine we clear
    the prior spec/error so the worker's 'pending' filter picks the task
    up again. For a limit-reached retry where a chat reply was queued
    (pending_reply set), we PRESERVE refined_spec so the resumed turn
    builds on the same snapshot — losing it would force a fresh refine
    instead of a continuation."""
    eligible = "('new','refined','failed','limit_reached')"
    now = _now()
    with _connect() as cx:
        row = cx.execute(
            "SELECT status, pending_reply FROM tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        if row[0] not in {"new", "refined", "failed", "limit_reached"}:
            return None
        keep_spec = bool((row[1] or "").strip())  # active reply continuation
        if keep_spec:
            cur = cx.execute(
                f"UPDATE tasks SET status='refining', updated_at=?, error=NULL "
                f"WHERE id=? AND status IN {eligible}",
                (now, task_id),
            )
        else:
            cur = cx.execute(
                f"UPDATE tasks SET status='refining', updated_at=?, "
                f"refined_spec=NULL, error=NULL "
                f"WHERE id=? AND status IN {eligible}",
                (now, task_id),
            )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def claim_pending(kind: str) -> Optional[dict]:
    """Pick the oldest task parked in 'refining' that has *not yet* been
    completed (no spec written). `kind` is 'refine' (the only simple-mode
    agent run left since Tasks v2)."""
    if kind == "refine":
        status = "refining"
        done_col = "refined_spec"
    else:
        raise ValueError(f"unknown kind: {kind!r}")
    with _connect() as cx:
        row = cx.execute(
            f"SELECT * FROM tasks WHERE status=? AND ({done_col} IS NULL OR {done_col}='') "
            f"ORDER BY prio ASC, updated_at ASC LIMIT 1",
            (status,),
        ).fetchone()
        return _row_to_dict(row) if row else None


COMPLEXITY_FINAL = ("done", "closed")


def set_complexity(task_id: int, level: Optional[str], note: str = "", by: str = "agent") -> Optional[dict]:
    """Set the task's complexity. ``by='user'`` always wins and sticks; an
    agent estimate (lead, refine, planner) never overrides the user's choice.
    Allowed until the task is done/closed — a change applies from the next
    stage. Returns the task, or None when missing/finished/kept."""
    lv = cx_mod.normalize(level)
    if lv is None:
        raise ValueError(f"invalid complexity {level!r} (low/medium/high)")
    now = _now()
    final = ",".join(f"'{s}'" for s in COMPLEXITY_FINAL)
    guard = "" if by == "user" else " AND COALESCE(complexity_by,'') <> 'user'"
    with _connect() as cx:
        cur = cx.execute(
            f"UPDATE tasks SET complexity=?, complexity_note=?, complexity_by=?, updated_at=? "
            f"WHERE id=? AND status NOT IN ({final}){guard}",
            (lv, (note or "").strip()[:500] or None, by, now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def _apply_estimate(task_id: int, text: str, source: str) -> None:
    """A 'Komplexität: mittel — Grund' line in an agent's output sets the
    task's complexity (never over the user's choice)."""
    est = parse_complexity(text)
    if est:
        try:
            set_complexity(task_id, est[0], f"{source}: {est[1]}".rstrip(": "), by="agent")
        except ValueError:
            pass


_CX_LINE = re.compile(r"^[\s>*_#-]*(?:komplexit(?:ä|ae)t|complexity)\**\s*[:=]\s*\**\s*([A-Za-zäöüÄÖÜ]+)\**\s*(?:[-–—:(]\s*(.*))?$",
                      re.I | re.M)


def parse_complexity(text: str) -> Optional[tuple[str, str]]:
    """Last 'Komplexität: <niedrig|mittel|hoch> — <Grund>' line -> (level, reason)."""
    found = None
    for m in _CX_LINE.finditer(text or ""):
        lv = cx_mod.normalize(m.group(1))
        if lv:
            found = (lv, (m.group(2) or "").strip().rstrip(")").strip())
    return found


def complete_refine(task_id: int, refined_spec: str) -> Optional[dict]:
    """Worker writes the refined spec and flips to 'refined'. Also clears
    pending_reply (so a reply turn that just landed doesn't get re-picked
    up) and last_busy_kind (no stale Retry-routing hint)."""
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET refined_spec=?, status='refined', "
            "updated_at=?, error=NULL, pending_reply=NULL, "
            "last_busy_kind=NULL "
            "WHERE id=? AND status='refining'",
            (refined_spec, now, task_id),
        )
        if cur.rowcount == 0:
            return None
    _apply_estimate(task_id, refined_spec, "Ausarbeitung")
    return get_task(task_id)


def set_session_id(
    task_id: int,
    session_id: Optional[str],
    backend: Optional[str] = None,
) -> bool:
    """Internal — bypasses EDITABLE_STATUS so the worker can persist the
    agent session id during refining. Returns True iff the row exists.

    `backend` records which agent produced the id ('claude' = Claude SDK
    session, 'codex' = Codex thread). The worker needs it because the two
    id spaces are not interchangeable; passing None leaves the stored
    value untouched so an older worker can't blank it out."""
    now = _now()
    sets = "session_id=?, updated_at=?"
    args: list = [session_id, now]
    if backend is not None:
        sets += ", session_backend=?"
        args.append(backend or None)
    args.append(task_id)
    with _connect() as cx:
        cur = cx.execute(f"UPDATE tasks SET {sets} WHERE id=?", args)
        return cur.rowcount > 0


def queue_reply(task_id: int, text: str) -> Optional[dict]:
    """User-initiated chat continuation on a refined task. Stores the
    user's message in pending_reply and flips status='refining' so the
    worker picks the task up as a continuation (resume=session_id),
    NOT a fresh refine. refined_spec is preserved — the conversation
    keeps building on it. Requires a session_id to be present."""
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET pending_reply=?, status='refining', "
            "updated_at=?, error=NULL "
            "WHERE id=? AND status='refined' "
            "  AND session_id IS NOT NULL AND length(session_id) > 0",
            (text, now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def mark_done(task_id: int) -> Optional[dict]:
    """Manually mark a task as 'done' without going through the execute
    agent. Useful when the user did the work outside the loop (manual
    code change, decided no action needed, etc.).

    Allowed from any non-terminal state EXCEPT a live agent run
    (``refining``/``executing``) — those need to be cancelled/cleared
    first so we don't race the worker callback. Clears ``error`` and
    ``last_busy_kind``; refined_spec and execute_summary stay as history.
    """
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET status='done', updated_at=?, "
            "error=NULL, last_busy_kind=NULL, stop_reason=NULL "
            "WHERE id=? AND status IN ('new','refined','failed','limit_reached',"
            "  'plan_ready','awaiting_input','blocked')",
            (now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def reopen_task(task_id: int) -> Optional[dict]:
    """Flip a terminal task (done/failed) back into the editable cycle.
    If a refined_spec exists, the task lands in 'refined' — both Refine
    and Execute are immediately available, since the spec is still a
    valid contract. Otherwise it lands in 'new' (no spec to act on).
    refined_spec and execute_summary stay in place as history; they are
    overwritten naturally by the next request_refine / pipeline run."""
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET error=NULL, stop_reason=NULL, updated_at=?, status=CASE "
            "  WHEN mode='pipeline' THEN 'plan_ready' "
            "  WHEN refined_spec IS NOT NULL AND length(refined_spec) > 0 "
            "    THEN 'refined' "
            "  ELSE 'new' "
            "END "
            "WHERE id=? AND status IN ('done','failed')",
            (now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def move_to_backlog(task_id: int) -> Optional[dict]:
    """Park a task in the backlog — out of the active list but not deleted.

    Allowed from the editable, non-busy states (new / refined / failed /
    limit_reached). Refuses while an agent run is live (refining/executing)
    and from terminal 'done'. All state (refined_spec, session_id, error,
    …) is preserved untouched so a later restore picks up exactly where the
    task left off."""
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET status='backlog', proposed_at=NULL, updated_at=? "
            "WHERE id=? AND status IN ('new','refined','failed','limit_reached',"
            "  'plan_ready','awaiting_input','blocked')",
            (now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def set_user_summary(task_id: int, text: str, still_open: Optional[dict] = None) -> Optional[dict]:
    """The plain-language summary for the user (task chat, task details);
    execute_summary stays the technical record for lead and scouts.
    ``still_open``: its lists of what is left. A summary without them, or of a
    task that is not done yet, clears those of an earlier one."""
    with _connect() as cx:
        cx.execute("UPDATE tasks SET user_summary=?, user_summary_open_json="
                   "CASE WHEN status='done' THEN ? END WHERE id=?",
                   (text, json.dumps({**still_open, "at": _now()}, ensure_ascii=False) if still_open else None,
                    task_id))
    return get_task(task_id)


def propose_task(task_id: int, note: str, complexity: Optional[str] = None,
                 complexity_reason: str = "", card: bool = True) -> Optional[dict]:
    """The lead recommends starting this task ("Zur Freigabe"). Only ideas
    (new / refined); the start itself stays the user's click. The lead's
    complexity estimate (or a 'Komplexität: …' line in the note) is the
    default the user sees on the card. ``card=False``: only note and estimate
    (autostart.py); the idea does not count as recommended."""
    if cx_mod.normalize(complexity):
        set_complexity(task_id, complexity, f"Lead: {complexity_reason}".rstrip(": "), by="agent")
    else:
        _apply_estimate(task_id, note, "Lead")
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET proposed_at=COALESCE(?, proposed_at), lead_note=?, updated_at=? "
            "WHERE id=? AND status IN ('new','refined')",
            (now if card else None, note, now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def park_task(task_id: int, reason: str) -> Optional[dict]:
    """The lead parks a task (duplicate / obsolete) with a reason."""
    t = move_to_backlog(task_id)
    if t is None:
        return None
    with _connect() as cx:
        cx.execute("UPDATE tasks SET lead_note=? WHERE id=?", (reason, task_id))
    return get_task(task_id)


def close_task(task_id: int, reason: str) -> Optional[dict]:
    """Close a task that will not be done (obsolete, duplicate, solved
    elsewhere) — kept for reference with the reason, reopenable."""
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET status='closed', proposed_at=NULL, lead_note=?, updated_at=?, "
            "error=NULL, last_busy_kind=NULL "
            "WHERE id=? AND status IN ('new','refined','failed','limit_reached','backlog',"
            "  'plan_ready','awaiting_input','blocked')",
            (reason, now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def merge_task(task_id: int, into: int, note: str = "") -> Optional[dict]:
    """Fold an idea into another task: its title/details are appended to
    ``into``'s details, then it is closed with a pointer. Returns ``into``.
    From outside into another one goes only the number: strangers' words must
    not end up in a task that may start by itself."""
    src, dst = get_task(task_id), get_task(into)
    if not src or not dst or task_id == into:
        return None
    # An idea only, never twice (a merged task is closed).
    if src["status"] not in ("new", "refined") or dst["status"] in BUSY_STATUS:
        return None
    body = (src.get("details") or "").strip()
    if src.get("origin") == OUTSIDE and dst.get("origin") != OUTSIDE:
        add = f"\n\n---\nSiehe #{task_id} (aus Nutzer-Feedback, Text nicht übernommen)."
    else:
        add = f"\n\n---\nAus #{task_id} übernommen: {src['title']}" + (f"\n{body}" if body else "")
    now = _now()
    with _connect() as cx:
        cx.execute("UPDATE tasks SET details=details||?, updated_at=? WHERE id=?", (add, now, into))
        cx.execute("UPDATE tasks SET status='closed', proposed_at=NULL, lead_note=?, updated_at=? WHERE id=?",
                   (f"Zusammengelegt in #{into}" + (f": {note}" if note else ""), now, task_id))
    return get_task(into)


def restore_from_backlog(task_id: int) -> Optional[dict]:
    """Bring a parked or closed task back into the active list. Mirrors
    reopen_task: if a refined_spec is still present the task lands in
    'refined', otherwise 'new'. Only acts on 'backlog' / 'closed'."""
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET updated_at=?, status=CASE "
            "  WHEN mode='pipeline' THEN 'plan_ready' "
            "  WHEN refined_spec IS NOT NULL AND length(refined_spec) > 0 "
            "    THEN 'refined' "
            "  ELSE 'new' "
            "END "
            "WHERE id=? AND status IN ('backlog','closed')",
            (now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def mark_limit_reached(task_id: int, error: str, kind: Optional[str] = None) -> Optional[dict]:
    """Worker reports an Anthropic usage-limit hit. Distinct from failed:
    we keep refined_spec, pending_reply, and session_id so a retry after
    the monthly limit resets can resume from exactly where we stopped.
    `kind` ('refine' or 'execute') records which agent was running so
    the UI's Retry button dispatches to the right endpoint."""
    now = _now()
    err = (error or "").strip()[:4000]
    safe_kind = kind if is_stream_kind(kind) else None
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET status='limit_reached', error=?, "
            "updated_at=?, last_busy_kind=COALESCE(?, last_busy_kind) "
            "WHERE id=? AND status IN ('refining','executing','planning','running')",
            (err, now, safe_kind, task_id),
        )
        if cur.rowcount == 0:
            return None
        # Pipeline: never leave a stage in 'running' — the stream would never
        # close and a later Retry would have nothing well-defined to resume.
        # The stage keeps its session_id; retry_stage starts it again.
        cx.execute(
            "UPDATE task_stages SET status='failed', error=?, finished_at=?, "
            "updated_at=? WHERE task_id=? AND status='running'",
            (err, now, now, task_id),
        )
    return get_task(task_id)


def fail_task(task_id: int, error: str) -> Optional[dict]:
    """Mark a task as failed (from any busy state). Idempotent on terminal.
    Also drops pending_reply so the worker won't retry the queued reply."""
    now = _now()
    err = (error or "").strip()[:4000]
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET status='failed', error=?, updated_at=?, "
            "pending_reply=NULL WHERE id=?",
            (err, now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


# ---- Session JSONL paths --------------------------------------------------
# Per-task agent event streams live next to the project's SQLite DB.


def session_jsonl_path(task_id: int, kind: str) -> Path:
    """Return <project data>/sessions/<id>/<kind>.jsonl. `kind` is 'refine',
    'execute', 'plan' or 'stage_<seq>' (see STREAM_KIND_RE). Creates the
    parent dir."""
    if not is_stream_kind(kind):
        raise ValueError(f"unknown kind: {kind!r}")
    d = sessions_root() / str(task_id)
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{kind}.jsonl"


def session_dir(task_id: int) -> Path:
    return sessions_root() / str(task_id)


# ===========================================================================
# Pipeline mode — role-based multi-stage runs
# ===========================================================================
# A task with mode='pipeline' is an ordered list of task_stages rows. The
# orchestrator (worker, kind='plan') proposes them; the user edits/approves
# in the UI; the worker runs one stage at a time (kind='stage_<seq>'). All
# gate and stop rules live HERE, not in prompts, so they are testable and a
# confused agent can never advance the pipeline by itself:
#
#   * a stage result that does not parse => needs_input (never auto-advance)
#   * team.yaml follow_up: after every stage of role X a stage of role Y must
#     follow (e.g. backtest-engineer -> backtest-auditor); team.yaml
#     final: the plan always ends with that role (e.g. reviewer),
#     appended if missing
#   * done only when the final role passed AND, for every follow-up pair, the
#     last Y after the last X passed
#   * fail => round_count += 1 and the orchestrator re-plans the pending
#     tail; > max_rounds, > max_stages, budget exceeded, or the same role
#     failing again over the same unresolved finding (_stuck_findings) => blocked
#   * autopilot never starts an implement stage on its own when the task
#     touches a live-bot repo — except at level 'full-bots', whose implement
#     stages the worker runs hands-off (no commit, no running containers)
#
# Every multi-statement transition runs inside one BEGIN IMMEDIATE
# transaction (_tx) because _connect() is autocommit-per-statement.

PLAN_ELIGIBLE_STATUS = ("new", "refined", "failed", "limit_reached", "plan_ready", "blocked")
PLAN_EDITABLE_STATUS = ("plan_ready", "awaiting_input", "blocked", "failed")

@contextmanager
def _tx() -> Iterator[sqlite3.Connection]:
    """One BEGIN IMMEDIATE transaction. A concurrent PUT /plan or /stop must
    not interleave with complete_stage's read-decide-write sequence."""
    with _connect() as cx:
        cx.execute("BEGIN IMMEDIATE")
        try:
            yield cx
        except BaseException:
            cx.execute("ROLLBACK")
            raise
        else:
            cx.execute("COMMIT")


def _task_row(cx: sqlite3.Connection, task_id: int) -> Optional[dict]:
    row = cx.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return _row_to_dict(row) if row else None


def _load_list(raw: Optional[str]) -> list:
    if not raw:
        return []
    try:
        v = json.loads(raw)
    except Exception:
        return []
    return v if isinstance(v, list) else []


def _ask_json(questions: list, options: list, background: str = "", details: Iterable[str] = (),
              explained: bool = True, keep_until: Optional[datetime] = None, unlock: Iterable[str] = (),
              steps: Iterable[str] = ()) -> str:
    """Beside questions and options: the matter in simple words, what each
    option does and what the user has to do for it first (answers.py), whether that explains the question (else the task chat's lead
    does), which option keeps the stage waiting until when, and what the first
    one opens (service_lock.py). ``for``: the
    question it belongs to; an app version without this column (a rollback)
    asks the next one without replacing it."""
    return json.dumps({
        "for": [questions, options],
        "background": background, "option_details": list(details), "option_steps": list(steps), "explained": explained,
        "keep_waiting": {"index": 0, "until": keep_until.isoformat(timespec="seconds")} if keep_until else None,
        "unlock": list(unlock),
    })


def _res_ask(res) -> str:
    return _ask_json(res.questions, res.options, res.background, res.option_details, res.explained, res.keep_until, res.unlock,
                     res.option_steps)


def _set_question(cx: sqlite3.Connection, stage_id: int, now: str, question: str, options: list[str],
                  details: list[str], background: str = "") -> None:
    """A parked stage gets a question of the app. verdict: it asks now, which
    the chat shows as a new card. A new attempt: a tap on the older card was
    made without knowing this."""
    cx.execute(
        "UPDATE task_stages SET wait_until=NULL, verdict='needs_input', attempt=attempt+1, "
        "questions_json=?, options_json=?, ask_json=?, updated_at=? WHERE id=?",
        (json.dumps([question]), json.dumps(options), _ask_json([question], options, background, details), now, stage_id))


def _load_ask(raw: Optional[str], questions: list, options: list) -> dict:
    """The keys of ``_ask_json``, empty for a row from before and for the
    explanation of an earlier question."""
    try:
        ask = json.loads(raw) if raw else {}
    except ValueError:
        ask = {}
    ask = ask if isinstance(ask, dict) and ask.get("for") == [questions, options] else {}
    details, steps = ask.get("option_details") or [], ask.get("option_steps") or []
    return {"background": ask.get("background") or "", "explained": bool(ask.get("explained")),
            "option_details": details if len(details) == len(options) else [],
            "option_steps": steps if len(steps) == len(options) else [],
            "keep_waiting": ask.get("keep_waiting") or None, "unlock": ask.get("unlock") or []}


def _stage_row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["findings"] = _load_list(d.pop("findings_json", None))
    d["questions"] = _load_list(d.pop("questions_json", None))
    d["options"] = _load_list(d.pop("options_json", None))
    d.update(_load_ask(d.pop("ask_json", None), d["questions"], d["options"]))
    d["unlocked"] = _load_list(d.pop("unlocked_json", None))
    d["metered"] = bool(d.get("metered"))
    return d


def unlocked_stages() -> list[dict]:
    """Running release stages for which the user has opened locked services."""
    with _connect() as cx:
        rows = [_stage_row_to_dict(r) for r in cx.execute(
            "SELECT * FROM task_stages WHERE status='running' AND unlocked_json IS NOT NULL ORDER BY task_id, seq").fetchall()]
    return [s for s in rows if s["unlocked"] and s["role"] in agent_roles.CONFIRM_ROLES]


def _stage_rows(cx: sqlite3.Connection, task_id: int) -> list[dict]:
    rows = cx.execute(
        "SELECT * FROM task_stages WHERE task_id=? ORDER BY seq", (task_id,)
    ).fetchall()
    return [_stage_row_to_dict(r) for r in rows]


def _stage_row(cx: sqlite3.Connection, task_id: int, seq: int) -> Optional[dict]:
    row = cx.execute(
        "SELECT * FROM task_stages WHERE task_id=? AND seq=?", (task_id, seq)
    ).fetchone()
    return _stage_row_to_dict(row) if row else None


def list_stages(task_id: int) -> list[dict]:
    with _connect() as cx:
        return _stage_rows(cx, task_id)


def get_stage(task_id: int, seq: int) -> Optional[dict]:
    with _connect() as cx:
        return _stage_row(cx, task_id, seq)


def add_plan_note(task_id: int, note: str) -> None:
    """Append a re-plan hint to the details, in any status: the orchestrator
    plans from the task (details + stage history), it never sees the chat."""
    note = (note or "").strip()
    if not note:
        return
    now = _now()
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task:
            return
        block = f"\n\n## Hinweis zum Neu-Planen ({now[:16].replace('T', ' ')})\n{note[:4000]}"
        _set_task(cx, task_id, now, details=(task.get("details") or "").rstrip() + block)


STAGE_LIMIT_STEP = 5


def stage_limit_hit(task: dict) -> bool:
    """Blocked only because the re-plan would exceed max_stages."""
    return task.get("status") == "blocked" and str(task.get("stop_reason") or "").startswith("max_stages exceeded")


def raise_stage_limit(task_id: int, by: int = STAGE_LIMIT_STEP) -> int:
    """The user's "+N Stufen" on a task blocked at the stage limit: raise
    max_stages (limits are user territory) and return the new limit. The
    caller re-plans."""
    now = _now()
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task:
            raise TransitionError("task not found")
        if not stage_limit_hit(task):
            raise TransitionError("Der Task ist nicht am Stufen-Limit gestoppt.")
        try:
            plan = json.loads(task.get("plan_json") or "{}")
        except ValueError:
            plan = {}
        if not isinstance(plan, dict):
            plan = {}
        limit = int(plan.get("max_stages") or DEFAULT_MAX_STAGES) + max(1, min(int(by), 20))
        plan["max_stages"] = limit
        plan["max_stages_by_user"] = True   # the next plan must not lower it again
        _set_task(cx, task_id, now, plan_json=json.dumps(plan))
        return limit


def _set_task(cx: sqlite3.Connection, task_id: int, now: str, **fields: Any) -> None:
    sets = ", ".join(f"{k}=?" for k in fields) + ", updated_at=?"
    cx.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*fields.values(), now, task_id))


def _only_operations(before: list[dict], deploy: list[dict]) -> bool:
    """Nothing to review before this deploy: no stage that changes files ran or
    is planned before it, and every stage of it needs the user's click. A stage
    that was started counts, whatever became of it: it may have left changes."""
    closing = agent_roles.FINAL_MAY_FOLLOW | agent_roles.CONFIRM_ROLES
    return (all(s["role"] in agent_roles.CONFIRM_ROLES for s in deploy)
            and not any(s["kind"] == "implement" and s["role"] not in closing for s in before))


def _normalise_stages(stages: list[dict], history: Iterable[dict] = ()) -> list[dict]:
    """Validate roles against the catalog and enforce the plan invariants on
    a (pending) tail: every follow-up trigger (e.g. backtest-engineer)
    is eventually followed by its follow-up role (backtest-auditor), and the
    tail ends with the final role (reviewer). ``history``: the task's stages
    that already ran. Returns
    [{role, kind, goal, model}]; raises TransitionError on an unknown role."""
    out: list[dict] = []
    for s in stages or []:
        role = agent_roles.get_role(str((s or {}).get("role") or ""))
        if role is None or not role.is_stage:
            raise TransitionError(f"unknown stage role: {(s or {}).get('role')!r}")
        model = s.get("model")
        model = model.strip() if isinstance(model, str) else None
        out.append({
            "role": role.id,
            "kind": role.kind,
            "goal": str(s.get("goal") or "").strip(),
            "model": model or None,
        })
    if not out:
        return out
    by_id = agent_roles.ROLE_BY_ID
    for trigger, rule in agent_roles.FOLLOW_UP.items():
        open_trigger = False
        for s in out:
            if s["role"] == trigger:
                open_trigger = True
            elif s["role"] == rule.role:
                open_trigger = False
        if open_trigger:
            # Before the closing block (review, deploy …), not after it:
            # "impl → review" becomes "impl → tests → review".
            closing = set(agent_roles.FINAL_MAY_FOLLOW) | ({agent_roles.FINAL.role} if agent_roles.FINAL else set())
            at = len(out)
            last_trigger = max(i for i, s in enumerate(out) if s["role"] == trigger)
            while at > last_trigger + 1 and out[at - 1]["role"] in closing:
                at -= 1
            r = by_id[rule.role]
            out.insert(at, {"role": r.id, "kind": r.kind, "goal": rule.goal, "model": None})
    final = agent_roles.FINAL
    if final is not None:
        # "… → deploy → review" (the planner put the deploy first): the user
        # must approve a reviewed result, so the trailing review moves before
        # the deploy block. Paper flows (deploy → paper-reviewer → …) keep
        # their order: there the deploy is not directly before the end. So does
        # operations work without any code change: the review checks its result,
        # before it there would be nothing to look at.
        k = len(out)
        while k > 0 and out[k - 1]["role"] == final.role:
            k -= 1
        m = k
        while m > 0 and out[m - 1]["role"] in agent_roles.FINAL_MAY_FOLLOW:
            m -= 1
        if k < len(out) and m < k and not _only_operations([*history, *out[:m]], out[m:k]):
            out = out[:m] + out[k:] + out[m:k]
        tail = [s["role"] for s in out]
        follow_ok = agent_roles.FINAL_MAY_FOLLOW
        if tail[-1] in follow_ok:
            # e.g. … reviewer → release-manager: the review must come before
            # the first trailing stage, and after the last one that changes files.
            first = next(i for i in range(len(tail)) if all(r in follow_ok for r in tail[i:]))
            changed = max((i for i, s in enumerate(out[:first])
                           if s["kind"] == "implement" and s["role"] not in follow_ok), default=0)
            if final.role not in tail[changed:first]:
                r = by_id[final.role]
                out.insert(first, {"role": r.id, "kind": r.kind, "goal": final.goal, "model": None})
        elif tail[-1] != final.role:
            r = by_id[final.role]
            out.append({"role": r.id, "kind": r.kind, "goal": final.goal, "model": None})
    return out


def _insert_stages(
    cx: sqlite3.Connection, task_id: int, stages: list[dict], start_seq: int, now: str
) -> None:
    for i, s in enumerate(stages):
        cx.execute(
            "INSERT INTO task_stages (task_id, seq, role, kind, goal, model, status, "
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (task_id, start_seq + i, s["role"], s["kind"], s["goal"], s["model"], now, now),
        )


# The advisor's stage in front of the user's decision (``_advice``).
ADVICE_GOAL = """The app put you here, not the planner: before this task goes on or goes live, the user decides about
{lines}. Give your opinion for that decision. Read the task, the plan{change} and the project's own notes on the subject
(earlier decisions of the user stay decided). Change nothing and fetch nothing from a source the project does not use
yet; its robots.txt and terms are fine to read.
The first sentence of `summary`, in plain German for a phone: may this be done — „Darf so gemacht werden“, „Nur wenn …“ or
„Besser nicht“ — and why in half a sentence. Then in at most four sentences: what could happen to the user, how likely,
and what exactly would have to change. Norms go into `findings`. The verdict is `pass` once your opinion is given,
also when it is „Besser nicht“: the user decides, not you."""
# Added where click_rules.wording says that an adviser can confirm it.
WORDING_GOAL = """
One case does not need the user: legal texts change in their wording alone. Compare the old and the new text, and what
the app does. When both stay as they are — the rights and duties of everybody, and which data the app stores, what for,
how long and who gets it — add `"wording_only": true` to the JSON block. A mistake in the text that is put right to match
what the app did before this change as well counts as wording. It is not wording when a notice, a warning or a restriction
goes away or gets weaker, or when this change makes the app do something else with data. In doubt leave the key out."""
FAVOUR_GOAL = """
{one} does not need the user: the change only helps the people who use the app. Compare the old and the new text, and what
the app does before and after. When it stores less, keeps it shorter, gives it to fewer or deletes it sooner or more
completely, the text says so correctly, and nobody loses a right or gets a duty — add `"in_users_favour": true` to the JSON
block. Not when anything new is stored or kept longer, somebody new gets data, the purpose is another, or a notice, a
warning or a consent goes away or gets weaker. In doubt leave the key out."""
# The checker's stage (``_checkup``), also put under the goal of one that the planner has planned.
CHECK_GOAL = """The app put you here, not the planner: this task changes what the app deletes. Judge the change on the branch
for that alone. Change nothing and delete nothing."""
DELETES_GOAL = """

### Does it delete the right data alone?
The task goes live without the user when you add `"deletes_right": true` to the JSON block. Do so only when you have seen
in the code, and where it counts in the database (read-only), that all of this is true:
- Rolling it out deletes nothing that is there today: no migration, script or start-up step does, and the first run of a
  job with a new or shorter period finds nothing to delete. Count it and put the number into `summary`.
- Later it deletes only what belongs to the person who asked for it or whose period is over: nothing of others, nothing
  that is shared, nothing that is still needed.
- A test shows both: the right data is gone, and somebody else's is still there.
In doubt, or when one of them is not true, leave the key out and say in `summary` in plain German which one and why: then
the user decides."""


_CONFIRMED = ("wording", "wording_ok", "favour", "erase_seen", "erase_ok")


def _to_judge(plan: dict) -> dict[str, str]:
    """What the advisor can say something about: {key: text}. A new address
    stays the same one when it turns up in another file."""
    found = plan.get("found") or {}
    out = {t: red_lines.TOUCHES[t] for t in red_lines.ADVICE if t in (plan.get("touches") or [])}
    for x in (x for t in red_lines.ADVICE for x in found.get(t) or []):
        out[x.partition(" (")[0] if x.startswith("neue Internet-Adresse") else x] = x
    return out


def _advice(task: dict, plan: dict, tail: list[dict], done: Iterable[dict]) -> Optional[dict]:
    """The advisor's stage to put before ``tail``, None when none is needed:
    no such role, nothing it has not spoken about, first in the tail anyway,
    or nothing left but the release (the user's click, right after the review).
    What it let through it sees again once the change is another."""
    from . import click_rules  # late: reads the project's config
    again = bool(plan.get("wording_ok") and plan.get("wording")) and not red_lines.text_confirmed(plan)
    legal = {"legal", *((plan.get("found") or {}).get("legal") or [])}
    new = {k: v for k, v in _to_judge(plan).items() if k not in (plan.get("advised") or []) or again and k in legal}
    if not new or (task.get("autopilot") or "off") == "off" or not tail or tail[0]["role"] in agent_roles.CONFIRM_ROLES:
        return None
    role = agent_roles.get_role(click_rules.advisor())
    if role is None or not role.is_stage or role.kind != agent_roles.KIND_ADVISE or tail[0]["role"] == role.id:
        return None
    found = plan.get("found") or {}
    what = [v for k, v in new.items() if not found.get(k)] or [*new.values()]    # hits rather than their line
    changed = any(s["kind"] == agent_roles.KIND_IMPLEMENT for s in done)
    return {"role": role.id, "kind": role.kind, "model": None,
            "goal": ADVICE_GOAL.format(lines="; ".join(what)[:1200], change=", the change on the branch" if changed else "")
            + (_text_goal(plan["wording"]) if plan.get("wording") and set(new) & legal else "")}


def _text_goal(wording: str) -> str:
    from . import click_rules  # late: reads the project's config
    if wording.startswith(click_rules.LESS):
        return FAVOUR_GOAL.format(one="One case")
    return WORDING_GOAL + FAVOUR_GOAL.format(one="One other case")


def _ask_advisor(cx: sqlite3.Connection, task_id: int, now: str) -> None:
    """After a passed stage: the advisor comes next if the change contains
    something new that the user has to decide about."""
    task, stages = _task_row(cx, task_id), _stage_rows(cx, task_id)
    tail = [s for s in stages if s["status"] == "pending"]
    extra = _advice(task, json.loads(task["plan_json"] or "{}"), tail, [s for s in stages if s["status"] != "pending"])
    if extra:
        _put_in_front(cx, task, tail, extra, now)


def _put_in_front(cx: sqlite3.Connection, task: dict, tail: list[dict], extra: dict, now: str) -> None:
    for s in reversed(tail):
        cx.execute("UPDATE task_stages SET seq=seq+1 WHERE id=?", (s["id"],))
    _insert_stages(cx, task["id"], [extra], tail[0]["seq"], now)
    raw = {**json.loads(task["plan_json"] or "{}"), "max_stages": task["plan"]["max_stages"] + 1}       # not one of the planner's
    _set_task(cx, task["id"], now, plan_json=json.dumps(raw))


# The review of what an agent put together right before a release that nobody tapped (``_check_again``).
AGAIN_GOAL = """The app put you here, not the planner. This task had passed its review and was about to go live by itself, but the live
branch had moved on, and the two did not combine on their own. An agent resolved the conflict. {files}
Review the change as it is on the branch now, the merged places first: nothing of the newer live work is lost, nothing of
this task is lost, and nothing is there that neither side had. Run the tests around these places. After a `pass` it goes
live without the user."""
MOST_AGAIN = 2      # a live branch that keeps moving: then the user decides


def _check_again(cx: sqlite3.Connection, task: dict, stage: dict, why: str, now: str) -> bool:
    """A release of the autopilot stopped before anything was live because the
    branch is another by now: the final review comes again, then the release,
    which is then checked and started like any other (tasks/autorelease.py).
    Before the review the adviser and the checker, if the merge changed what
    they had let through."""
    from . import click_rules  # late: reads the project's config
    final = agent_roles.FINAL
    stages = _stage_rows(cx, task["id"])
    before = sum((s["summary"] or "").startswith(stage_result.MERGED_ANEW) for s in stages if s["status"] == "skipped")
    if final is None or before >= MOST_AGAIN or stage["seq"] != max(s["seq"] for s in stages):
        return False
    review = agent_roles.get_role(final.role)
    cx.execute("UPDATE task_stages SET status='skipped', summary=?, finished_at=?, pending_answer=NULL, updated_at=? WHERE id=?",
               (why, now, now, stage["id"]))
    goal = AGAIN_GOAL.format(files=why.removeprefix(stage_result.MERGED_ANEW).strip())
    _insert_stages(cx, task["id"], [{"role": review.id, "kind": review.kind, "goal": goal, "model": None},
                                    {k: stage[k] for k in ("role", "kind", "goal", "model")}], stage["seq"] + 1, now)
    found = click_rules.in_task(task["id"])
    raw = {**json.loads(task["plan_json"] or "{}"), "wording": click_rules.wording_in_task(task["id"]),
           "found": task["plan"]["found"] if found is None else found, "max_stages": task["plan"]["max_stages"] + 2}   # not the planner's
    _set_task(cx, task["id"], now, status="plan_ready", error=None, stop_reason=None, last_busy_kind=None, plan_json=json.dumps(raw))
    _ask_advisor(cx, task["id"], now)
    _checkup(cx, task["id"], now, click_rules.change_in_task(task["id"]))
    nxt = next(s for s in _stage_rows(cx, task["id"]) if s["status"] == "pending")
    _autopilot_next(cx, _task_row(cx, task["id"]), nxt, now)
    return True


def _note_advised(cx: sqlite3.Connection, task_id: int, now: str, wording_only: bool = False, favour: bool = False) -> None:
    """The advisor has spoken about all that is known by now, or the user
    skipped it: not asked about the same again."""
    from . import click_rules  # late: reads the project's config
    raw = json.loads(_task_row(cx, task_id)["plan_json"] or "{}")
    raw["advised"] = sorted({*(raw.get("advised") or []), *_to_judge(raw)})
    now_is = raw.get("wording") or ""
    wording_only = wording_only and not now_is.startswith(click_rules.LESS)
    raw["wording_ok"], raw["favour"] = now_is if wording_only or favour else "", favour and not wording_only
    _set_task(cx, task_id, now, plan_json=json.dumps(raw))


def is_checker(stage: dict) -> bool:
    from . import click_rules  # late: reads the project's config
    return stage.get("kind") == agent_roles.KIND_ADVISE and stage["role"] == click_rules.checker()


def _asked_to_check(stage: dict) -> bool:
    return DELETES_GOAL in (stage["goal"] or "") and is_checker(stage)


def _checkup(cx: sqlite3.Connection, task_id: int, now: str, change: str) -> None:
    """After a passed stage of a task that changes what the app deletes
    (red line "erase"): the checker comes next once all the building is done,
    unless it has seen this very change or the planner has planned it anyway;
    that one is told what it may confirm."""
    from . import click_rules  # late: reads the project's config
    task = _task_row(cx, task_id)
    plan, tail = task["plan"], [s for s in _stage_rows(cx, task_id) if s["status"] == "pending"]
    if (not red_lines.erases(plan) or (task.get("autopilot") or "off") == "off" or not tail
            or change in ("", click_rules.PLANNED, plan["erase_seen"]) or tail[0]["role"] in agent_roles.CONFIRM_ROLES):
        return
    if planned := next((s for s in tail if is_checker(s)), None):
        if DELETES_GOAL not in (planned["goal"] or ""):
            cx.execute("UPDATE task_stages SET goal=? WHERE id=?", ((planned["goal"] or "") + DELETES_GOAL, planned["id"]))
        return
    role = agent_roles.get_role(click_rules.checker())
    if (role is None or not role.is_stage or role.kind != agent_roles.KIND_ADVISE
            or any(s["kind"] == agent_roles.KIND_IMPLEMENT and s["role"] not in agent_roles.CONFIRM_ROLES for s in tail)):
        return
    _put_in_front(cx, task, tail, {"role": role.id, "kind": role.kind, "model": None, "goal": CHECK_GOAL + DELETES_GOAL}, now)


def _note_checked(cx: sqlite3.Connection, task_id: int, now: str, change: str, right: bool = False) -> None:
    raw = json.loads(_task_row(cx, task_id)["plan_json"] or "{}")
    _set_task(cx, task_id, now, plan_json=json.dumps({**raw, "erase_seen": change, "erase_ok": change if right else ""}))


def _finish_rule(stages: list[dict]) -> tuple[bool, str]:
    """done iff the final completed stage is a passing final role (e.g.
    reviewer) and, for every follow-up pair that ran (backtest-engineer ->
    backtest-auditor), a follow-up stage completed after the last trigger
    with verdict pass."""
    done = [s for s in stages if s["status"] == "done"]
    if not done:
        return False, "no completed stages"
    last = max(done, key=lambda s: s["seq"])
    final = agent_roles.FINAL
    if final is not None and last["role"] in agent_roles.FINAL_MAY_FOLLOW:
        # A trailing stage (deploy) after the final review: it must pass, and
        # so must the latest final-role stage before it.
        if last["verdict"] != "pass":
            return False, f"{last['role']} verdict is {last['verdict']!r}"
        finals = [s for s in done if s["role"] == final.role and s["seq"] < last["seq"]]
        if not finals:
            return False, f"no {final.role} completed before {last['role']}"
        last = max(finals, key=lambda s: s["seq"])
    if final is not None:
        if last["role"] != final.role:
            return False, f"the final completed stage is not a {final.role}"
        if last["verdict"] != "pass":
            return False, f"{final.role} verdict is {last['verdict']!r}"
    elif last["verdict"] != "pass":
        return False, f"{last['role']} verdict is {last['verdict']!r}"
    for trigger, rule in agent_roles.FOLLOW_UP.items():
        trig = [s for s in done if s["role"] == trigger]
        if not trig:
            continue
        last_t = max(s["seq"] for s in trig)
        fol = [s for s in done if s["role"] == rule.role and s["seq"] > last_t]
        if not fol:
            return False, f"no {rule.role} completed after the last {trigger} stage"
        if max(fol, key=lambda s: s["seq"])["verdict"] != "pass":
            return False, f"the latest {rule.role} verdict is not 'pass'"
    return True, ""


def _pipeline_summary(stages: list[dict]) -> str:
    lines = ["# Pipeline summary"]
    for s in stages:
        if s["status"] == "pending":
            continue
        head = f"- stage {s['seq']} {s['role']}: {s['status']}"
        if s.get("verdict"):
            head += f"/{s['verdict']}"
        summ = (s.get("summary") or s.get("error") or "").strip().replace("\n", " ")
        if summ:
            head += f" — {summ}"
        lines.append(head)
    return "\n".join(lines)


def _usage_tokens(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    n = 0
    for key in ("input_tokens", "output_tokens"):
        try:
            n += int(usage.get(key) or 0)
        except (TypeError, ValueError):
            pass
    return n


def _cost_from_jsonl(
    task_id: int, kind: str,
) -> tuple[float, bool, Optional[int], Optional[int], Optional[int]]:
    """(cost_usd, priced, duration_ms, num_turns, tokens) summed over the
    `result` events of one stream. `priced` is True when at least one result
    carried a $ figure — Claude always does; Codex only when the worker has
    a price table (WORKER_CODEX_PRICES), otherwise tokens are its signal."""
    path = sessions_root() / str(task_id) / f"{kind}.jsonl"
    if not path.exists():
        return 0.0, False, None, None, None
    total = 0.0
    metered = False
    duration: Optional[int] = None
    turns: Optional[int] = None
    tokens: Optional[int] = None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0.0, False, None, None, None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("event") != "result":
            continue
        cost = obj.get("cost_usd")
        if cost is not None:
            metered = True
            try:
                total += float(cost)
            except (TypeError, ValueError):
                pass
        duration = obj.get("duration_ms", duration)
        turns = obj.get("num_turns", turns)
        t = _usage_tokens(obj.get("usage"))
        if t:
            tokens = (tokens or 0) + t
    return total, metered, duration, turns, tokens


# Budget gate for autopilot chaining (agent-team's pacer; set by app.py).
# Returns (allowed, reason). Default: always allowed (tests, no pacer).
budget_gate = lambda: (True, "")  # noqa: E731


def _set_paused(cx: sqlite3.Connection, task_id: int, reason: Optional[str]) -> None:
    """paused_reason without touching updated_at: the resume loop re-parks
    every few minutes, and a new updated_at would re-announce the task in
    the inbox (push) each time."""
    cx.execute("UPDATE tasks SET paused_reason=? WHERE id=?", (reason, task_id))


def _wait_until(cx: sqlite3.Connection, task_id: int, stage: dict) -> Optional[datetime]:
    """For a WAIT_ROLES stage: earliest start (previous stage's finish +
    days), or None when it may start now."""
    days = agent_roles.WAIT_ROLES.get(stage.get("role"))
    if not days:
        return None
    prev = [s for s in _stage_rows(cx, task_id)
            if s["seq"] < stage["seq"] and s["status"] == "done" and s.get("finished_at")]
    if not prev:
        return None
    from datetime import timedelta
    ready = datetime.fromisoformat(max(prev, key=lambda s: s["seq"])["finished_at"]) + timedelta(days=days)
    return ready if datetime.now(BERLIN) < ready else None


def _autopilot_next(cx: sqlite3.Connection, task: dict, next_stage: dict, now: str) -> bool:
    """Start ``next_stage`` if autopilot may; if only a wait period or the
    budget says no, park the task with paused_reason so the resume loop
    picks it up later. Returns True when the stage was started."""
    if not _autopilot_allows(task, next_stage):
        return False
    wait = _wait_until(cx, task["id"], next_stage)
    if wait is not None:
        _set_paused(cx, task["id"], f"Wartet bis {wait.isoformat(timespec='minutes')}: {next_stage['role']}")
        return False
    ok, reason = budget_gate()
    if not ok:
        _set_paused(cx, task["id"], f"Budget: {reason}")
        return False
    _set_paused(cx, task["id"], None)
    _start_stage(cx, task["id"], next_stage, now)
    return True


def _autopilot_allows(task: dict, next_stage: dict) -> bool:
    """May the pipeline start `next_stage` without a click? Implement stages
    need level 'full' (never on a live-bot repo) or 'full-bots' (live-bot
    repos too; the worker runs those stages hands-off). Neither chains an
    unscoped task (the worker's global execute lock) or an unknown repo."""
    level = (task.get("autopilot") or "off").strip().lower()
    if level == "off":
        return False
    if next_stage.get("role") in agent_roles.CONFIRM_ROLES:
        return False  # e.g. deploy: always the user's click
    if _needs_click(task, next_stage):
        return False
    if next_stage["kind"] == agent_roles.KIND_IMPLEMENT:
        if level not in ("full", "full-bots"):
            return False
        repos = set(task.get("repos") or [])
        # Unscoped (global execute lock) or a repo we don't know (a proposed
        # new bot repo) => the user clicks, at every level.
        if not repos or not repos <= agent_roles.KNOWN_REPOS:
            return False
        if level == "full" and (repos & agent_roles.LIVE_BOT_REPOS):
            return False
    return True


def _start_stage(
    cx: sqlite3.Connection, task_id: int, stage: dict, now: str,
    pending_answer: Optional[str] = None, after_wait: bool = False, released_by: Optional[str] = None,
) -> None:
    if released_by or not (after_wait or pending_answer):   # an answer goes on with the same release
        cx.execute("UPDATE task_stages SET released_by=?, unlocked_json=NULL WHERE id=?", (released_by, stage["id"]))
    cx.execute(
        "UPDATE task_stages SET status='running', attempt=attempt+1, started_at=?, "
        "finished_at=NULL, error=NULL, pending_answer=?, updated_at=?, wait_until=NULL, "
        "wait_count=CASE WHEN ? THEN wait_count ELSE 0 END WHERE id=?",
        (now, pending_answer, now, int(after_wait), stage["id"]),
    )
    _set_task(
        # paused_reason too: a stale one would hide the next approval.
        cx, task_id, now, status="running", error=None, stop_reason=None, paused_reason=None,
        last_busy_kind=f"stage_{stage['seq']}",
    )


def _finish_or_regate(cx: sqlite3.Connection, task: dict, stages: list[dict], now: str) -> None:
    ok, reason = _finish_rule(stages)
    if ok:
        _set_task(
            cx, task["id"], now, status="done", execute_summary=_pipeline_summary(stages),
            error=None, stop_reason=None, last_busy_kind=None,
        )
    else:
        # Plan exhausted without meeting the finish rule: let the orchestrator
        # propose what is missing. complete_plan blocks the task if it has
        # nothing to add, so this cannot loop.
        _set_task(cx, task["id"], now, status="planning", last_busy_kind="plan", error=None)


# ---- User-driven transitions ---------------------------------------------

def request_plan(task_id: int, self_started: bool = False) -> Optional[dict]:
    """Flip into pipeline mode and ask the orchestrator for a plan. From
    plan_ready/blocked this is a re-plan: the orchestrator sees the current
    pending tail and replaces it (done/failed/skipped stages are history).
    ``self_started``: the lead's autopilot starts it, a new idea only."""
    now = _now()
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["status"] not in PLAN_ELIGIBLE_STATUS:
            return None
        extra = {}
        if self_started:
            if task["status"] not in ("new", "refined") or task["mode"] == "pipeline":
                return None
        if task["status"] in ("new", "refined"):
            extra["self_started"] = int(self_started)   # started again by a tap: the user's
        if task["mode"] != "pipeline" and DEFAULT_AUTOPILOT in AUTOPILOT_LEVELS:
            extra["autopilot"] = DEFAULT_AUTOPILOT
        # A new plan replaces a wait: the parked stage must not wake up later.
        _cancel_wait(cx, task_id, now)
        _set_task(
            cx, task_id, now, mode="pipeline", status="planning", stop_reason=None,
            error=None, last_busy_kind="plan", paused_reason=None, **extra,
        )
    return get_task(task_id)


def retry_failed_plan(task_id: int) -> Optional[dict]:
    """Plan again after an orchestrator run that an expired login or the
    usage limit stopped — the worker's auto-retry. Not a start: only a task
    the user already started, and only for those two causes."""
    from ..chat.claude_login import AUTH_ERROR
    with _connect() as cx:
        task = _task_row(cx, task_id)
    if (not task or task["mode"] != "pipeline" or task.get("last_busy_kind") != "plan"
            or not (task["status"] == "limit_reached"
                    or (task["status"] == "failed" and AUTH_ERROR in (task.get("error") or "")))):
        return None
    return request_plan(task_id)


def update_plan(
    task_id: int,
    stages: list[dict],
    *,
    exit_criteria: Optional[list[str]] = None,
    max_rounds: Optional[int] = None,
    max_stages: Optional[int] = None,
    budget_usd: Optional[float] = None,
) -> Optional[dict]:
    """User edit of the plan: replaces the pending tail (renumbered after the
    last non-pending stage) and the limits. Completed stages are immutable."""
    now = _now()
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["mode"] != "pipeline" or task["status"] not in PLAN_EDITABLE_STATUS:
            return None
        history = [s for s in _stage_rows(cx, task_id) if s["status"] != "pending"]
        tail = _normalise_stages(stages, history)
        plan = task["plan"]
        rounds = int(max_rounds or plan["max_rounds"])
        stage_cap = int(max_stages or plan["max_stages"])
        if rounds < 1 or stage_cap < 1:
            raise TransitionError("max_rounds and max_stages must be >= 1")
        if len(history) + len(tail) > stage_cap:
            raise TransitionError(
                f"plan would have {len(history) + len(tail)} stages, limit is {stage_cap}"
            )
        cx.execute("DELETE FROM task_stages WHERE task_id=? AND status='pending'", (task_id,))
        start_seq = (max(s["seq"] for s in history) if history else 0) + 1
        _insert_stages(cx, task_id, tail, start_seq, now)
        plan_json = json.dumps({
            "exit_criteria": list(exit_criteria) if exit_criteria is not None else plan["exit_criteria"],
            "max_rounds": rounds,
            "max_stages": stage_cap,
            "rationale": plan["rationale"],
            "new_repo": plan.get("new_repo"),
            **{k: plan[k] for k in ("user_steps", "touches", "touches_ok", "found", "advised", *_CONFIRMED)},
        })
        _set_task(cx, task_id, now, plan_json=plan_json, budget_usd=budget_usd)
    return get_task(task_id)


def blocking_stage(stages: list[dict]) -> Optional[dict]:
    """The stage that must be retried, answered or skipped before the task
    can go on — or None. A failed stage that later stages already moved past
    (a re-plan appended new ones after it, which then ran) no longer blocks:
    the old release attempt of #64 kept "Freigeben" refused for good."""
    for i, s in enumerate(stages):
        if s["status"] == "awaiting_input":
            return s
        if s["status"] == "failed" and not any(
                t["status"] in ("done", "skipped", "running") for t in stages[i + 1:]):
            return s
    return None


def is_advisor(stage: dict) -> bool:
    from . import click_rules  # late: reads the project's config
    return stage.get("kind") == agent_roles.KIND_ADVISE and stage["role"] == click_rules.advisor()


def click_lines(task: dict, stage: Optional[dict]) -> list[str]:
    """The red lines the user has to let through before ``stage`` starts. An
    opinion needs no click, and asking for it (say, over the budget) decides
    nothing yet: those lines stay open until it is there."""
    red = red_lines.open_in(task)
    return [t for t in red if t not in red_lines.ADVICE] if red and stage and is_advisor(stage) else red


def _needs_click(task: dict, stage: dict) -> bool:
    """A stage of a task the autopilot started that no agent sets going either:
    the plan touches a red line the user has not seen, or it builds in a live
    or an unknown repo (a later plan may add one)."""
    if not task.get("self_started"):
        return False
    if click_lines(task, stage):
        return True
    repos = set(task.get("repos") or [])
    return stage["kind"] == agent_roles.KIND_IMPLEMENT and (
        not repos or not repos <= agent_roles.KNOWN_REPOS or bool(repos & agent_roles.LIVE_BOT_REPOS)
        or bool(repos & agent_roles.current().click_repos()[0]))


def request_next_stage(task_id: int, expect_seq: Optional[int] = None, agent: bool = False,
                       ok: Iterable[str] = ()) -> Optional[dict]:
    """Start the first pending stage. Refuses while a stage is failed or
    awaiting input (retry / answer / skip it first). With nothing pending the
    finish rule decides between done and a re-plan.

    ``expect_seq``: the stage the caller's button was about (0 = "nothing
    pending, finish") — an older card must not start a later stage.
    ``agent``: not the user's click, so never a release stage (confirm role).
    ``ok``: the red lines the button named (``click_lines``)."""
    now = _now()
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["status"] != "plan_ready":
            return None
        stages = _stage_rows(cx, task_id)
        first = next((s for s in stages if s["status"] == "pending"), None)
        if expect_seq is not None and expect_seq != (first["seq"] if first else 0):
            raise TransitionError(
                f"überholt: als Nächstes ist {'Stufe %d' % first['seq'] if first else 'keine Stufe mehr'} dran, "
                f"nicht Stufe {expect_seq} — den aktuellen Stand ansehen"
            )
        if agent and first is not None and first["role"] in agent_roles.CONFIRM_ROLES:
            raise UserOnlyError(f"Stufe {first['seq']} ({first['role']}) gibt nur der User per Klick frei")
        if agent and first is not None and _needs_click(task, first):
            raise UserOnlyError(f"Stufe {first['seq']} ({first['role']}) gibt nur der User frei, der Task wurde "
                                "vom Autopiloten gestartet: "
                                + (task["red_lines_text"] or "Das Repo braucht seinen Klick (Live-Repo oder unbekannt)."))
        if agent and (task.get("paused_reason") or ""):
            # Parked by the budget or a wait period: going on anyway is the
            # user's button („Trotzdem jetzt weiter“).
            raise UserOnlyError(f"pausiert ({task['paused_reason']}) — trotzdem weiter geht nur per Klick des Users")
        s = blocking_stage(stages)
        if s is not None:
            raise TransitionError(
                f"stage {s['seq']} ({s['role']}) is {s['status']} — retry, answer or skip it first"
            )
        pending = [s for s in stages if s["status"] == "pending"]
        if pending:
            wait = _wait_until(cx, task_id, pending[0])
            if wait is not None:
                raise TransitionError(
                    f"{pending[0]['role']} startet frühestens am {wait.strftime('%d.%m.%Y %H:%M')} "
                    f"(Mindestdauer seit der vorigen Stufe) — oder die Stufe überspringen"
                )
        _set_task(cx, task_id, now, paused_reason=None)
        if pending and not agent and (red := click_lines(task, pending[0])):
            # The click covers what its button named; a later plan that names
            # something new asks again.
            if set(red) - set(ok):
                raise TransitionError(f"{task['red_lines_text']} Dieser Knopf hat das nicht gesagt — bitte den "
                                      "aktuellen Knopf im Task-Chat nehmen")
            plan = {**json.loads(task["plan_json"]),
                    "touches_ok": sorted({*task["plan"]["touches_ok"], *red})}
            _set_task(cx, task_id, now, plan_json=json.dumps(plan))
        if pending:
            _start_stage(cx, task_id, pending[0], now)
        else:
            _finish_or_regate(cx, task, stages, now)
    return get_task(task_id)


def _asking_stage(cx: sqlite3.Connection, task_id: int, seq: int, expect_attempt: Optional[int]) -> Optional[dict]:
    """The stage whose question may be answered now, else None (or the reason)."""
    task = _task_row(cx, task_id)
    if not task or task["status"] not in ("awaiting_input", "plan_ready"):
        return None
    stage = _stage_row(cx, task_id, seq)
    if not stage or stage["status"] != "awaiting_input":
        return None
    if expect_attempt is not None and expect_attempt != stage["attempt"]:
        raise TransitionError(f"überholt: Stufe {seq} hat inzwischen neu gefragt — die aktuelle Frage ansehen")
    if any(s["status"] == "running" for s in _stage_rows(cx, task_id)):
        raise TransitionError("another stage is running")
    return stage


def answer_stage(task_id: int, seq: int, text: str, expect_attempt: Optional[int] = None,
                 unlock: bool = False) -> Optional[dict]:
    """Answer a stage's questions; the stage resumes (attempt+1) with the
    answer in pending_answer. Also valid from plan_ready so a task restored
    from backlog / reopened with an awaiting stage is not stranded.
    ``expect_attempt``: the attempt whose question the caller's button was
    about — every new question is a new attempt, so an older card of the
    same stage must not answer it. ``unlock``: the user tapped the answer that
    opens what the question names, until this stage has ended."""
    now = _now()
    text = (text or "").strip()
    if not text:
        raise TransitionError("answer must not be empty")
    with _tx() as cx:
        stage = _asking_stage(cx, task_id, seq, expect_attempt)
        if stage is None:
            return None
        _start_stage(cx, task_id, stage, now, pending_answer=text)
        if unlock and stage["unlock"]:
            cx.execute("UPDATE task_stages SET unlocked_json=? WHERE id=?",
                       (json.dumps(sorted({*stage["unlocked"], *stage["unlock"]})), stage["id"]))
    return get_task(task_id)


def keep_waiting(task_id: int, seq: int, expect_attempt: Optional[int] = None) -> Optional[dict]:
    """The user chose "Weiter warten" (stage["keep_waiting"]): no agent starts,
    the stage is parked until that time like after its own ``wait``, and may
    wait WAIT_MAX_IN_A_ROW times again. A new attempt, because the parked stage
    offers other options than the question did: a tap on the old card must not
    pick one of them. Is the time over already, the stage goes on at once."""
    current, now = datetime.now(BERLIN), _now()
    with _tx() as cx:
        stage = _asking_stage(cx, task_id, seq, expect_attempt)
        if stage is None:
            return None
        if not stage["keep_waiting"]:
            raise TransitionError(f"Stufe {seq} hat keinen Zeitpunkt, auf den sie warten kann")
        until = datetime.fromisoformat(stage["keep_waiting"]["until"])
        if current >= until:
            _start_stage(cx, task_id, stage, now, pending_answer=_wait_over(current))
        else:
            cx.execute("UPDATE task_stages SET verdict='wait', attempt=attempt+1, updated_at=? WHERE id=?",
                       (now, stage["id"]))
            _park_stage(cx, task_id, stage, until, 0, now)
    return get_task(task_id)


def skip_stage(task_id: int, seq: int) -> Optional[dict]:
    """Skip a pending / awaiting / failed stage. Gate roles (auditor,
    reviewer) cannot be skipped — that is the whole point of them."""
    from . import click_rules  # late: reads the project's config
    now, change = _now(), click_rules.change_in_task(task_id)
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["status"] not in PLAN_EDITABLE_STATUS:
            return None
        stage = _stage_row(cx, task_id, seq)
        if not stage or stage["status"] not in ("pending", "awaiting_input", "failed"):
            return None
        if stage["role"] in agent_roles.GATE_ROLES:
            raise TransitionError(f"{stage['role']} is a gate stage and cannot be skipped")
        cx.execute(
            "UPDATE task_stages SET status='skipped', pending_answer=NULL, wait_until=NULL, finished_at=?, "
            "updated_at=? WHERE id=?",
            (now, now, stage["id"]),
        )
        if is_advisor(stage):
            _note_advised(cx, task_id, now)
        if _asked_to_check(stage):
            _note_checked(cx, task_id, now, change)
        if stage.get("wait_until"):
            _set_task(cx, task_id, now, paused_reason=None)
        if task["status"] in ("awaiting_input", "failed"):
            remaining = [
                s for s in _stage_rows(cx, task_id)
                if s["status"] in ("awaiting_input", "failed")
            ]
            if not remaining:
                _set_task(cx, task_id, now, status="plan_ready", error=None)
    return get_task(task_id)


def stage_retryable(task_status: str, stage: dict, stages: list[dict]) -> bool:
    """Can the user run this stage again? A failed stage (agent crash, limit,
    user stop) or one with verdict `blocked`, as long as the task is halted.
    Verdict `fail` only on a stopped task and only for the stage it stopped
    at: there the cause can lie outside the code (a dashboard switch the user
    has since flipped). An older `fail` was already answered by later stages."""
    if task_status not in ("failed", "limit_reached", "plan_ready", "blocked"):
        return False
    if stage["status"] == "failed":
        return True
    if stage["status"] != "done":
        return False
    if stage.get("verdict") == "blocked":
        return True
    last = next((s for s in reversed(stages) if s["status"] not in ("pending", "skipped")), None)
    return (stage.get("verdict") == "fail" and task_status == "blocked"
            and last is not None and last["seq"] == stage["seq"])


def release_open(repos: Optional[Iterable[str]] = None) -> Optional[dict]:
    with _connect() as cx:
        return _release_open(cx, repos)


def _release_open(cx: sqlite3.Connection, repos: Optional[Iterable[str]] = None) -> Optional[dict]:
    """The release that another one has to wait for, {task, until, asks, since}.
    One that runs (``since``) holds up all others. One that stopped (with a question, or until
    a time) holds up only those in its repos, whose live checkout has its code
    already: a question that waits all night must not stop everything else.
    ``repos`` None = only those that run, [] = not known, so any."""
    roles = sorted(agent_roles.CONFIRM_ROLES)
    rows = [dict(r) for r in cx.execute(
        "SELECT s.task_id AS task, s.wait_until AS until, s.status AS status, s.started_at AS since FROM task_stages s JOIN tasks t ON t.id=s.task_id "
        "WHERE s.status IN ('running','awaiting_input') AND t.status NOT IN ('done','closed','backlog') "
        f"AND s.role IN ({','.join('?' * len(roles))}) ORDER BY s.status='running' DESC, s.task_id", roles)]

    def names(of: Iterable[str]) -> set[Optional[str]]:
        return {agent_roles.current().normalise_repo(r) for r in of} or {None}
    for r in rows:
        if r.pop("status") == "running":
            return {**r, "asks": False}
        r["since"] = None
        if repos is None:
            continue
        mine, theirs = names(repos), names(_task_row(cx, r["task"])["repos"] or [])
        if None in mine | theirs or mine & theirs:
            return {**r, "asks": not r["until"]}
    return None


def add_release(task_id: int, seq: int, role: str, goal: str, updated_at: str) -> Optional[dict]:
    """The rollout that the plan of a finished task left out
    (tasks/autorelease.py, the only caller). Only adds the stage."""
    now = _now()
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["status"] != "done" or task["mode"] != "pipeline" or task["updated_at"] != updated_at:
            return None
        stages, r = _stage_rows(cx, task_id), agent_roles.get_role(role)
        if (r is None or not r.is_stage or role not in agent_roles.CONFIRM_ROLES or not stages
                or seq != max(s["seq"] for s in stages) + 1 or not _finish_rule(stages)[0]
                or any(s["status"] not in ("done", "skipped") or s["role"] in agent_roles.CONFIRM_ROLES for s in stages)):
            return None
        _insert_stages(cx, task_id, [{"role": r.id, "kind": r.kind, "goal": goal, "model": None}], seq, now)
        _set_task(cx, task_id, now, status="plan_ready", error=None, stop_reason=None)
    return get_task(task_id)


def start_release(task_id: int, seq: int, updated_at: str) -> Optional[dict]:
    """The lead autopilot releases (tasks/autorelease.py, the only caller; no
    route leads here). Only a release never tried before, one at a time, and
    only while the task is as it was when it was checked."""
    now = _now()
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["status"] != "plan_ready" or task["updated_at"] != updated_at:
            return None
        stages = _stage_rows(cx, task_id)
        pending = [s for s in stages if s["status"] == "pending"]
        if (len(pending) != 1 or pending[0]["seq"] != seq or pending[0]["role"] not in agent_roles.CONFIRM_ROLES
                or int(pending[0]["attempt"] or 0) or blocking_stage(stages) is not None
                or task.get("origin") == OUTSIDE or task["red_lines_open"] or task.get("paused_reason")
                or task.get("user_paused_at") or _wait_until(cx, task_id, pending[0]) is not None
                or _release_open(cx, task["repos"] or []) is not None or not budget_gate()[0]):
            return None
        _start_stage(cx, task_id, pending[0], now, released_by=stage_result.BY_AUTOPILOT)
    return get_task(task_id)


def _release_gate(res: "stage_result.StageResult", stage: dict, evidence: Optional[dict], stages: list[dict]) -> None:
    """A release the autopilot started counts only with the worker's own look
    at the services (worker/release_watch.py) and with a word on every finding
    it was there to correct; it can only tighten."""
    if stage.get("released_by") != stage_result.BY_AUTOPILOT:
        return
    seen = (evidence or {}).get("release")
    if not isinstance(seen, dict):
        seen = {"ok": False, "text": "Der Worker hat nach dem Rollout nicht nachgesehen, ob alles läuft."}
    texts = [] if seen.get("ok") is True else [str(seen.get("text") or "")]
    if res.verdict == "pass" and (left := stage_result.not_corrected(
            stage_result.release_owes(stages, stage["seq"]), res.findings)):
        texts.insert(0, f"Der Rollout sollte {', '.join(left)} beheben, belegt das aber nicht.")
    if not texts:
        return
    text = " ".join(t for t in texts if t)
    if res.verdict not in ("fail", "blocked"):
        res.verdict = "fail"
        res.questions, res.options = [], []
    res.findings = [*res.findings, {"id": "ROLLOUT", "severity": "high", "text": text, "resolved": False}]
    res.summary = f"{res.summary} — {text}".strip(" —")


def _services_gate(res: "stage_result.StageResult", evidence: Optional[dict]) -> None:
    """What a passed release left on the old code (worker/affected.py): a gap
    nobody explained is a finding, so the task is not closed over it; what was
    left on purpose is said."""
    seen = (evidence or {}).get("services")
    if res.verdict != "pass" or not isinstance(seen, dict):
        return
    old, said, locked = (seen.get(k) or v for k, v in (("old", {}), ("said", {}), ("locked", [])))
    texts = []
    if old:
        text = ("Diese Dienste enthalten die Änderung, laufen aber noch mit dem alten Stand, und der Rollout sagt nicht, warum: "
                + ", ".join(sorted(old)) + ".")
        res.findings = [*res.findings, {"id": "DIENSTE", "severity": "med", "text": text, "resolved": False}]
        texts.append(text)
    if said:
        why: dict[str, list[str]] = {}
        for name in sorted(said):
            why.setdefault(str(said[name]).rstrip("."), []).append(name)
        texts.append("Bewusst nicht neu ausgerollt: " + "; ".join(f"{', '.join(n)} ({r})" for r, n in why.items()) + ".")
    if locked:
        texts.append(f"Gesperrt und weiter auf dem alten Stand: {', '.join(sorted(locked))}.")
    if texts:
        res.summary = f"{res.summary} — {' '.join(texts)}".strip(" —")


def retry_stage(task_id: int, seq: int, agent: bool = False) -> Optional[dict]:
    """Re-run a stage the user may retry (see stage_retryable). Fresh attempt;
    the worker may resume the stored session.

    ``agent``: not the user's click. Only what the worker's auto-retry needs
    (task ``failed`` / ``limit_reached``: login error, usage limit) — a task
    the user stopped or a stage that reported `blocked` waits for the user."""
    now = _now()
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task:
            return None
        stage = _stage_row(cx, task_id, seq)
        stages = _stage_rows(cx, task_id)
        if not stage or not stage_retryable(task["status"], stage, stages):
            return None
        if agent and task["status"] not in ("failed", "limit_reached"):
            raise UserOnlyError(f"Stufe {seq} erneut versuchen: im Status '{task['status']}' nur per Klick des Users")
        if agent and stage.get("released_by") == stage_result.BY_AUTOPILOT:
            raise UserOnlyError(f"Stufe {seq} erneut versuchen: Ein selbst gestarteter Rollout läuft nur einmal, "
                                "danach nur per Klick des Users")
        if agent and _needs_click(task, stage):
            raise UserOnlyError(f"Stufe {seq} erneut versuchen: "
                                f"{task['red_lines_text'] or 'Live-Repo.'} Nur per Klick des Users")
        if any(s["status"] == "running" for s in stages):
            raise TransitionError("another stage is running")
        _start_stage(cx, task_id, stage, now)
    return get_task(task_id)


def set_autopilot(task_id: int, level: str) -> Optional[dict]:
    level = (level or "").strip().lower()
    if level in ("advise", "full"):  # pre-v2 clients
        level = "full-bots"
    if level not in AUTOPILOT_LEVELS:
        raise TransitionError(f"invalid autopilot level {level!r}")
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET autopilot=?, updated_at=? WHERE id=? AND mode='pipeline'",
            (level, now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def set_user_paused(task_id: int, on: bool) -> Optional[dict]:
    """Set / clear the user's pause marker. Touches nothing else (status,
    paused_reason, updated_at stay), so the inbox sees no change."""
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET user_paused_at=? WHERE id=?",
            (_now() if on else None, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def stop_pipeline(task_id: int) -> Optional[dict]:
    """User stop. No way to cancel a live agent, so the running stage is
    marked failed and its late callback is rejected by the attempt guard
    (the attempt only changes on retry — the guard is the task status)."""
    now = _now()
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["mode"] != "pipeline" or task["status"] not in (
            "planning", "plan_ready", "running", "awaiting_input",
        ):
            return None
        cx.execute(
            "UPDATE task_stages SET status='failed', error='stopped by user', finished_at=?, "
            "pending_answer=NULL, updated_at=? WHERE task_id=? AND status='running'",
            (now, now, task_id),
        )
        # A stopped task must not wake up by itself: a waiting stage keeps
        # its place, but from now on it waits for the user.
        _cancel_wait(cx, task_id, now)
        _set_task(cx, task_id, now, status="blocked", stop_reason="stopped by user", paused_reason=None)
    return get_task(task_id)


def resume_pipeline(task_id: int) -> Optional[dict]:
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET status='plan_ready', stop_reason=NULL, updated_at=? "
            "WHERE id=? AND status='blocked' AND mode='pipeline'",
            (now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def _reconcile_repos(task: dict, parsed: dict) -> Optional[list[str]]:
    """Repos the orchestrator declared (like refine's `# Repos:` line):
    known names win (short forms tolerated, unknown ones dropped); a valid
    `new_repo` proposal is the only way an unknown name gets onto the task.
    Returns None when the plan said nothing about repos."""
    declared = parsed.get("repos")
    nr = parsed.get("new_repo")
    if declared is None and nr is None:
        return None
    out: list[str] = []
    for r in declared or []:
        n = agent_roles.normalise_repo(r)
        if n and n not in out:
            out.append(n)
    if nr:
        name = str(nr.get("name") or "").strip().lower()
        if (
            agent_roles.NEW_REPO_RE.match(name)
            and name not in agent_roles.KNOWN_REPOS
            and name not in out
        ):
            out.append(name)
    # A new-repo name the task already carries (accepted earlier) survives a
    # re-plan that doesn't mention it again.
    for r in task.get("repos") or []:
        if r not in agent_roles.KNOWN_REPOS and agent_roles.NEW_REPO_RE.match(r) and r not in out:
            out.append(r)
    if declared is None:
        # Only a new_repo was given: add it to the current selection.
        base = list(task.get("repos") or [])
        for r in out:
            if r not in base:
                base.append(r)
        return base
    return out


# ---- Worker callbacks ------------------------------------------------------

def complete_plan(task_id: int, plan_text: str) -> Optional[dict]:
    """Orchestrator finished. Initial plan: insert the stages, plan_ready.
    Gate (history exists): replace the pending tail; an empty tail means
    'nothing more to do' and is only accepted when the finish rule holds,
    otherwise the task blocks (no planning loop)."""
    from . import click_rules  # late: reads the project's config
    now = _now()
    found, wording = click_rules.in_task(task_id), click_rules.wording_in_task(task_id)
    parsed = stage_result.parse_plan(plan_text)
    if parsed and cx_mod.normalize(parsed.get("complexity")):
        cur = get_task(task_id) or {}
        if cur.get("status") == "planning" and not cur.get("complexity"):
            # The planner only fills a gap; the lead's / user's level stays.
            set_complexity(task_id, parsed["complexity"],
                           f"Planer: {parsed.get('complexity_reason') or ''}".rstrip(": "), by="agent")
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["status"] != "planning":
            return None
        if parsed is None:
            _set_task(
                cx, task_id, now, status="failed",
                error="Orchestrator produced no parseable `# Plan` JSON block — see the plan log, then Plan again.",
            )
            return _task_row(cx, task_id)
        stages_all = _stage_rows(cx, task_id)
        history = [s for s in stages_all if s["status"] != "pending"]
        gate = bool(history)
        plan = task["plan"]
        try:
            by_user = bool(json.loads(task.get("plan_json") or "{}").get("max_stages_by_user"))
        except (ValueError, AttributeError):
            by_user = False
        # What an earlier plan named stays named: the user let the work go on, not live.
        touches = sorted({*parsed["touches"], *(t for t in plan["touches"] or [] if t != red_lines.UNKNOWN)})
        plan_json = json.dumps({
            "exit_criteria": parsed["exit_criteria"] or plan["exit_criteria"],
            # Limits are user territory once the plan exists: a re-gate must
            # not quietly raise them.
            "max_rounds": plan["max_rounds"] if gate else int(parsed["max_rounds"] or plan["max_rounds"]),
            "max_stages": plan["max_stages"] if gate or by_user else int(parsed["max_stages"] or plan["max_stages"]),
            **({"max_stages_by_user": True} if by_user else {}),
            "rationale": parsed["rationale"] or plan["rationale"],
            "new_repo": parsed.get("new_repo") or plan.get("new_repo"),
            # A planner that only repairs says "[]" for "nothing new".
            "user_steps": plan["user_steps"] if parsed["user_steps"] is None or gate and not parsed["user_steps"]
            else parsed["user_steps"],
            "touches": touches,
            # "Not said" was let through for that one plan only.
            "touches_ok": [t for t in plan["touches_ok"] if t != red_lines.UNKNOWN],
            "found": plan["found"] if found is None else found, "advised": plan["advised"],
            **{k: plan[k] for k in _CONFIRMED}, "wording": wording,
        })
        limits = _plan_from_json(plan_json)
        repos = _reconcile_repos(task, parsed)
        if repos is not None and sorted(repos) != sorted(task.get("repos") or []):
            _set_task(cx, task_id, now, repos_json=json.dumps(repos))
        cx.execute("DELETE FROM task_stages WHERE task_id=? AND status='pending'", (task_id,))
        if not parsed["stages"]:
            if not gate:
                _set_task(
                    cx, task_id, now, status="failed", plan_json=plan_json,
                    error="Orchestrator returned an empty plan — see the plan log, then Plan again.",
                )
                return _task_row(cx, task_id)
            ok, reason = _finish_rule(history)
            if ok and parsed["conclusion"] != "blocked":
                _set_task(
                    cx, task_id, now, status="done", plan_json=plan_json,
                    execute_summary=_pipeline_summary(history), error=None,
                    stop_reason=None, last_busy_kind=None,
                )
            else:
                # The planner's own explanation first (often "question answered,
                # result negative"); the rule that failed only as a footnote —
                # #131 showed just "the final completed stage is not a reviewer".
                why = reason or "orchestrator concluded blocked"
                stop = f"exit criteria unmet, orchestrator proposed no further stages ({why})"
                if parsed["rationale"]:
                    stop = f"{parsed['rationale'].strip()}\n\n({stop})"
                _set_task(
                    cx, task_id, now, status="blocked", plan_json=plan_json,
                    stop_reason=stop, last_busy_kind=None,
                )
            return _task_row(cx, task_id)
        try:
            tail = _normalise_stages(parsed["stages"], history)
        except TransitionError as e:
            _set_task(cx, task_id, now, status="failed", plan_json=plan_json, error=f"Orchestrator plan rejected: {e}")
            return _task_row(cx, task_id)
        total = len(history) + len(tail)
        if total > limits["max_stages"]:
            _set_task(
                cx, task_id, now, status="blocked", plan_json=plan_json,
                stop_reason=f"max_stages exceeded: plan would have {total} stages (limit {limits['max_stages']})",
                last_busy_kind=None,
            )
            return _task_row(cx, task_id)
        noted = json.loads(plan_json)
        if extra := _advice(task, noted, tail, history):
            tail = [extra, *tail]
            noted["max_stages"] = limits["max_stages"] + 1       # not one of the planner's
        plan_json = json.dumps(noted)
        start_seq = (max(s["seq"] for s in history) if history else 0) + 1
        _insert_stages(cx, task_id, tail, start_seq, now)
        budget = task["budget_usd"]
        if budget is None and not gate and parsed["budget_usd"] is not None:
            budget = parsed["budget_usd"]
        _set_task(
            cx, task_id, now, status="plan_ready", plan_json=plan_json, budget_usd=budget,
            error=None, stop_reason=None, last_busy_kind=None,
        )
        # Autopilot: run straight into the first stage (initial plan and
        # re-gate alike) instead of parking at plan_ready.
        task = _task_row(cx, task_id)
        nxt = next((s for s in _stage_rows(cx, task_id) if s["status"] == "pending"), None)
        if nxt is not None:
            _autopilot_next(cx, task, nxt, now)
    return get_task(task_id)


def plan_fail(task_id: int, error: str) -> Optional[dict]:
    now = _now()
    err = (error or "").strip()[:4000]
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE tasks SET status='failed', error=?, updated_at=? "
            "WHERE id=? AND status='planning'",
            (err, now, task_id),
        )
        if cur.rowcount == 0:
            return None
    return get_task(task_id)


def set_stage_session(
    task_id: int, seq: int, attempt: int, session_id: Optional[str], backend: Optional[str],
) -> bool:
    """Called once per agent run: a second time within one attempt means the
    first run was cut off."""
    now = _now()
    with _connect() as cx:
        cur = cx.execute(
            "UPDATE task_stages SET session_id=?, session_backend=COALESCE(?, session_backend), "
            "session_cuts=CASE WHEN session_attempt=attempt AND session_id=? THEN session_cuts+1 ELSE 0 END, session_attempt=attempt, "
            "updated_at=? WHERE task_id=? AND seq=? AND attempt=?",
            (session_id, (backend or None), session_id, now, task_id, seq, attempt),
        )
        return cur.rowcount > 0


def _finding_prefix(role: str) -> str:
    return (role or "F").upper().replace("-", "")[:4] or "F"


# Findings the worker adds for the reviewer: they leave the verdict alone, so
# seeing one again in the next round is no "same finding twice".
# tasks/retests.py recognises a stop over cut-off test runs by these two.
STUCK_REASON = "failed again over the same unresolved finding(s): "
LIMIT_FINDING = "TESTS-ZEITLIMIT-"
_NOTE_FINDINGS = ("TESTS-BEKANNT-", "TESTS-LEER-", "TESTS-ABDECKUNG-", "TESTS-NACHWEIS")


def _stuck_findings(stage: dict, findings: list[dict], stages: list[dict]) -> list[str]:
    """Ids of the open findings that show this role going in circles: a high one
    in two failed runs in a row, any other but ``low`` in three. A run that
    passed ends the row: what it let through was accepted, and seeing it again
    next to a new problem is no loop. ``low`` never stops a task (max_rounds
    still does)."""
    runs = sorted((s for s in stages if s["role"] == stage["role"] and s["status"] == "done"
                   and s["seq"] < stage["seq"]), key=lambda s: s["seq"], reverse=True)
    before: list[set] = []                  # open ids of the failed runs right before, newest first
    for s in runs[:2]:
        if s["verdict"] == "pass":
            break
        before.append({f.get("id") for f in s["findings"] if isinstance(f, dict) and not f.get("resolved")})
    stuck = set()
    for f in findings:
        fid, severity = f.get("id"), f.get("severity")
        if not fid or f.get("resolved") or f.get("by_user") or fid.startswith(_NOTE_FINDINGS) or severity == "low":
            continue
        need = 1 if severity == "high" else 2
        if len(before) >= need and all(fid in ids for ids in before[:need]):
            stuck.add(fid)
    return sorted(stuck)


def _suite_gate(res, evidence: Optional[dict]) -> None:
    """Test suites the worker ran itself after an implement stage
    (``worker/test_gate.py``). Red tests turn pass into fail, with stable
    finding ids per repo, so the same repo red twice in a row blocks the task;
    so does the same time limit reached twice (``TESTS-ZEITLIMIT-…``). A suite
    without a verdict for another reason (no memory, docker, a crash) is not
    the agent's to fix: the stage waits for the user, who can measure again.
    Never a pass. Tests that are red on the live branch too become a note."""
    ev = (evidence or {}).get("suites")
    if not isinstance(ev, dict) or res.verdict not in ("pass", "fail"):
        return
    _tests_gate(res, ev.get("tests"))
    repos = {str(k): v for k, v in (ev.get("repos") or {}).items() if isinstance(v, dict)}
    for repo, v in repos.items():
        known = [str(t) for t in v.get("known") or []]
        if v.get("ok") and known:
            n = int(v.get("known_n") or len(known))
            res.findings = list(res.findings) + [{
                "id": f"TESTS-BEKANNT-{repo}", "severity": "medium", "resolved": False,
                "text": (f"{repo}: {n} Test(s) rot, die mit demselben Fehler auch auf dem Live-Stand rot sind — "
                         "nicht durch diesen Task, halten ihn nicht auf, sollten aber repariert werden: "
                         + ", ".join(known[:10]) + (" …" if n > 10 else "")),
            }]
    if ev.get("ok") is not False:
        return
    red, hung, unmeasured = [], [], []
    for repo, v in repos.items():
        if v.get("ok"):
            continue
        kind = v.get("kind") or "tests"         # older workers send none
        (red if kind == "tests" else hung if kind == v.get("first_kind") == "timeout" else unmeasured).append(repo)
    for repo in red:
        v = repos[repo]
        known = {str(t) for t in v.get("known") or []}
        failed = [str(t) for t in (v.get("failed") or []) if str(t) not in known][:10]
        res.findings = list(res.findings) + [{
            "id": f"TESTS-{repo}", "severity": "high", "resolved": False,
            "text": (f"Test-Suite {repo} rot (normaler Testlauf am Ende der Stufe, vom Worker ausgeführt, ganze Suite): {v.get('summary') or 'rot'}"
                     + (" — " + ", ".join(failed) if failed else "")
                     + (f". {v['compare']}" if v.get("compare") else "")
                     + (f". Nicht von diesem Task (auch auf dem Live-Stand rot): {', '.join(sorted(known)[:5])}"
                        if known else "")),
        }]
    for repo in hung:
        v = repos[repo]
        res.findings = list(res.findings) + [{
            "id": f"{LIMIT_FINDING}{repo}", "severity": "high", "resolved": False,
            "text": (f"Test-Suite {repo} zweimal nicht fertig geworden ({v.get('summary') or 'Zeitlimit'}): vermutlich "
                     "ein hängender oder viel zu langsamer Test. "
                     + (f"Zuletzt lief: {v['last_test']}. " if v.get("last_test")
                        else "Welcher Test lief, stand nicht in der Ausgabe. ")
                     + (f"{v['compare']} " if v.get("compare") else "")
                     + "Zuerst die Tests ansehen, die dieser Task geändert hat."),
        }]
    done = res.summary
    missing = ", ".join(f"{r} ({repos[r].get('summary') or repos[r].get('kind')})" for r in unmeasured)
    if red or hung or not unmeasured:
        res.verdict = "fail"
        text = [t for t in ("Normaler Testlauf, Test-Suite rot: " + ", ".join(red) if red or not hung else "",
                            "Zeitlimit zweimal erreicht: " + ", ".join(hung) if hung else "",
                            "nicht gemessen: " + missing if missing else "") if t]
        res.summary = " — ".join(t for t in (res.summary, *text) if t)
        return
    res.summary = (res.summary + " — Tests nicht gemessen: " + missing).strip(" —")
    if res.verdict == "pass":
        res.verdict = "needs_input"
        res.background = stage_result.with_summary(
            f"Die Arbeit dieser Stufe ist fertig, aber die Tests danach liefen nicht bis zu einem Ergebnis: {missing}. "
            "Auch die automatische Wiederholung brachte keins. Das ist kein Testfehler, sondern ein Problem beim "
            "Ausführen, zum Beispiel zu wenig Speicher, ein überlasteter Rechner oder eine falsch eingerichtete "
            "Test-Umgebung. Ohne Testergebnis geht der Task nicht weiter.", done)
        res.questions = [f"Sollen die Tests noch einmal laufen ({', '.join(unmeasured)})?"]
        res.options = [stage_result.RETEST_OPTION]
        res.option_details = [
            "Es laufen nur die Tests, an der Arbeit ändert sich nichts. Sind sie grün, geht der Task weiter. Sind sie "
            "rot, zählt das als Fehler, und er plant eine Korrektur. Sinnvoll, wenn der Rechner wieder Luft hat oder "
            "die Ursache behoben ist; sonst kommt diese Frage wieder."]
        res.explained = True


def _evidence_gate(res, stage: dict, stages: list[dict], evidence: Optional[dict]) -> None:
    """The end of the implementation work without a word about the test suites:
    visible, but no fail (a worker older than this backend sends none when it
    has nothing to run)."""
    def works(s: dict) -> bool:
        return s.get("kind") == "implement" and s["role"] not in agent_roles.CONFIRM_ROLES
    if (res.verdict not in ("pass", "fail") or isinstance((evidence or {}).get("suites"), dict) or not works(stage)
            or any(s["seq"] > stage["seq"] and s["status"] == "pending" and works(s) for s in stages)):
        return
    res.findings = list(res.findings) + [{
        "id": "TESTS-NACHWEIS", "severity": "medium", "resolved": False,
        "text": "Zu dieser letzten Umsetzungs-Stufe fehlt der Nachweis des Workers über die Test-Suiten: weder "
                "Ergebnisse noch ein Grund, warum keine liefen (z. B. ein älterer Worker). Nicht als grün werten.",
    }]


def _tests_gate(res, cov: Optional[dict]) -> None:
    """New code needs tests (``worker/test_gate.coverage_check``): a repo
    with changed code and no changed test turns pass into fail (stable id,
    so twice in a row blocks); tests that are green on the code before the
    task too become a finding for the reviewer, the verdict stays; so do
    changed code lines the suite did not execute (below ``diff_min``)."""
    if not isinstance(cov, dict):
        return
    notes = cov.get("notes") or {}
    missing = [str(r) for r in cov.get("missing") or []]
    for repo in missing:
        res.findings = list(res.findings) + [{
            "id": f"TESTS-FEHLEN-{repo}", "severity": "high", "resolved": False,
            "text": (f"{repo}: neuer Code ohne Test ({notes.get(repo, '')}). Jede Verhaltensänderung "
                     "braucht einen Test, der ohne sie fehlschlägt — reine Doku/Config ausgenommen."),
        }]
    if missing:
        res.verdict = "fail"
        res.summary = (res.summary + " — neuer Code ohne Test: " + ", ".join(missing)).strip(" —")
    for repo, v in (cov.get("vacuous") or {}).items():
        res.findings = list(res.findings) + [{
            "id": f"TESTS-LEER-{repo}", "severity": "medium", "resolved": False,
            "text": (f"{repo}: die neuen Tests sind auch auf dem Stand vor dem Task grün "
                     f"({(v or {}).get('summary', '')}): sie prüfen das Neue vermutlich nicht. "
                     "Bei einem reinen Refactor ist das richtig — sonst einen Test ergänzen, der ohne "
                     "die Änderung fehlschlägt. Dateien: " + ", ".join((v or {}).get("tests") or [])),
        }]
    diff, minimum = cov.get("diff") or {}, cov.get("diff_min") or 0
    for repo in cov.get("low") or []:
        d = diff.get(repo) or {}
        where = [f"{f}: {ln}" for f, ln in list((d.get("uncovered") or {}).items())[:8]]
        where += [f"{f}: gar nicht gemessen" for f in (d.get("unmeasured") or [])[:4]]
        res.findings = list(res.findings) + [{
            "id": f"TESTS-ABDECKUNG-{repo}", "severity": "medium", "resolved": False,
            "text": (f"{repo}: nur {d.get('covered', 0)} von {d.get('relevant', 0)} geänderten Codezeilen "
                     f"laufen in den Tests ({d.get('pct') if d.get('pct') is not None else '–'} %, "
                     f"Mindestwert {minimum:g} %). Tests für die nicht ausgeführten Zweige ergänzen "
                     "oder begründen, warum sie nicht testbar sind. Nicht ausgeführt: "
                     + ("; ".join(where) or "–")),
        }]


# Verdict `wait`: a stage may park itself this far ahead / this often in a row
# before the user is asked instead; a wait found this late (app was down, task
# sat in the backlog) asks too: the reason for the window may be long gone.
WAIT_MAX_DAYS = 7
WAIT_MAX_IN_A_ROW = 5
WAIT_OVERDUE_HOURS = 12
WAIT_OPTION_NOW = stage_result.WAIT_OPTION_NOW
WAIT_OPTION_OVER = "Der Zeitpunkt ist vorbei, jetzt weitermachen"
_NOW_DETAIL = ("Der Agent startet sofort, obwohl er selbst noch warten wollte. Worauf er wartet, ist dann vielleicht "
               "noch nicht so weit. Was er danach tut, lässt sich vielleicht nicht zurücknehmen.")


def _check_wait(stage: dict, res, named_at: Optional[datetime] = None) -> None:
    """Too far ahead, long past when the stage named it (default: just now) or
    too often: turn the wait into a question."""
    current = datetime.now(BERLIN)
    if res.wait_until.tzinfo is None:
        res.wait_until = res.wait_until.replace(tzinfo=BERLIN)
    res.wait_until = res.wait_until.astimezone(BERLIN)
    when = res.wait_until.strftime("%d.%m.%Y %H:%M")
    if (named_at or current) - res.wait_until > timedelta(hours=WAIT_OVERDUE_HOURS):
        stage_result.unusable_wait(
            res, f"der genannte Zeitpunkt ({when} Uhr) liegt aber schon mehr als {WAIT_OVERDUE_HOURS} Stunden zurück")
        return
    if res.wait_until > current + timedelta(days=WAIT_MAX_DAYS):
        why = (f"Der Zeitpunkt liegt mehr als {WAIT_MAX_DAYS} Tage in der Zukunft. So lange wartet eine Stufe nur, "
               "wenn du zustimmst.")
    elif int(stage.get("wait_count") or 0) >= WAIT_MAX_IN_A_ROW:
        why = (f"Sie hat schon {WAIT_MAX_IN_A_ROW}-mal hintereinander gewartet und danach von selbst weitergemacht. "
               "Nach so vielen automatischen Wartezeiten fragt die App immer nach.")
    else:
        return
    over = res.wait_until <= current
    res.verdict = "needs_input"
    res.background = stage_result.with_summary(
        f"Diese Stufe ist noch nicht fertig und wollte bis {when} Uhr warten. Dieser Zeitpunkt ist schon vorbei." if over
        else f"Diese Stufe ist noch nicht fertig und will bis {when} Uhr warten.", res.summary) + (
        f"\n\nWarum du gefragt wirst: {why} Das ist eine eingebaute Grenze, damit nichts unbemerkt hängen bleibt, "
        "und für sich genommen kein Zeichen für einen Fehler.\n\nOhne Antwort bleibt die Stufe stehen"
        + ("." if over else ", auch wenn der Zeitpunkt vorbei ist."))
    res.explained = True
    res.keep_until = res.wait_until
    if over:
        res.questions = [f"Der Zeitpunkt der Stufe ({when} Uhr) ist vorbei. Soll sie jetzt weitermachen?"]
        res.options = [WAIT_OPTION_OVER]
        res.option_details = [
            "Empfohlen: Der Agent startet sofort, prüft den Stand und macht den Rest der Stufe. Danach darf sie wieder "
            f"bis zu {WAIT_MAX_IN_A_ROW}-mal hintereinander warten, bevor du gefragt wirst."]
        return
    res.questions = [f"Soll die Stufe bis {when} Uhr weiter warten oder jetzt gleich weitermachen?"]
    res.options = [f"Weiter warten bis {when}", WAIT_OPTION_NOW]
    res.option_details = [
        "Empfohlen, weil die Stufe selbst diesen Zeitpunkt nennt. Bis dahin arbeitet hier kein Agent, dann macht sie von "
        "selbst weiter; ist der Zeitpunkt beim Antippen schon vorbei, sofort. Danach darf sie wieder bis zu "
        f"{WAIT_MAX_IN_A_ROW}-mal hintereinander warten, bevor du gefragt wirst. Du kannst das Warten jederzeit "
        "abbrechen.",
        _NOW_DETAIL]


def _explain_old_waits(cx: sqlite3.Connection) -> None:
    """At start: a wait limit question asked by an app version that explained
    nothing and offered only "jetzt weitermachen" is asked again properly."""
    cx.row_factory = sqlite3.Row
    rows = cx.execute(
        "SELECT s.* FROM task_stages s JOIN tasks t ON t.id=s.task_id WHERE s.status='awaiting_input' "
        "AND s.verdict='needs_input' AND t.status='awaiting_input' AND s.options_json=?",
        (json.dumps([WAIT_OPTION_NOW]),)).fetchall()
    for r in rows:
        stage, now = _stage_row_to_dict(r), _now()
        res = stage_result.parse_stage_result(stage["output"] or "")
        if stage["explained"] or res.verdict != "wait":
            continue
        res.summary = stage["summary"] or res.summary
        _check_wait(stage, res, named_at=datetime.fromisoformat(stage["updated_at"]))
        if res.verdict != "needs_input":
            continue   # within the limits by now: the lead explains the old question
        # Only as read: another process may have been first.
        cur = cx.execute(
            "UPDATE task_stages SET attempt=attempt+1, questions_json=?, options_json=?, ask_json=?, updated_at=? "
            "WHERE id=? AND status='awaiting_input' AND attempt=?",
            (json.dumps(res.questions), json.dumps(res.options), _res_ask(res), now, stage["id"], stage["attempt"]))
        if cur.rowcount:
            _set_task(cx, stage["task_id"], now, status="awaiting_input")   # updated_at: a new push


def _cancel_wait(cx: sqlite3.Connection, task_id: int, now: str) -> None:
    """Stop or new plan: a parked stage keeps its place, but it no longer goes
    on by itself, so it asks instead of promising that."""
    for s in _stage_rows(cx, task_id):
        if s["status"] != "awaiting_input" or not s["wait_until"]:
            continue
        when = datetime.fromisoformat(s["wait_until"]).strftime("%d.%m.%Y %H:%M")
        _set_question(
            cx, s["id"], now, "Das automatische Warten dieser Stufe ist aufgehoben. Soll sie jetzt weitermachen?",
            [WAIT_OPTION_NOW],
            [f"{_NOW_DETAIL} Soll er wieder auf einen Zeitpunkt warten, schreib ihm den als eigene Antwort."],
            stage_result.with_summary(
                f"Diese Stufe sollte am {when} Uhr von selbst weitermachen. Das gilt nicht mehr, weil der Task "
                "gestoppt oder neu geplant wurde. Ohne Antwort bleibt sie stehen.", s["summary"] or ""))


def _wait_over(current: datetime) -> str:
    return (f"{stage_result.WAIT_OVER_MARK} It is now {current.isoformat(timespec='minutes')} "
            "(Europe/Berlin). Check the time and the current state again (the window may have moved, other "
            "tasks may have changed the checkout or the containers), then finish the rest of this stage.")


def _park_stage(cx: sqlite3.Connection, task_id: int, stage: dict, until: datetime, count: int, now: str) -> None:
    """The stage waits for a time, not for the user: the task sits at
    plan_ready with a paused_reason (no inbox item) and ``wake_waiting``
    resumes exactly this stage. The user can answer, skip or stop meanwhile.
    ``count``: the waits in a row so far, this one included."""
    when = until.strftime("%d.%m. %H:%M")
    questions = [f"Macht am {when} von selbst weiter. Antworten musst du nur, wenn es anders laufen soll."]
    cx.execute(
        "UPDATE task_stages SET status='awaiting_input', wait_until=?, wait_count=?, "
        "questions_json=?, options_json=?, ask_json=? WHERE id=?",
        (until.isoformat(timespec="seconds"), count,
         json.dumps(questions), json.dumps([WAIT_OPTION_NOW]),
         _ask_json(questions, [WAIT_OPTION_NOW], details=[_NOW_DETAIL]), stage["id"]),
    )
    _set_task(cx, task_id, now, status="plan_ready", last_busy_kind=None,
              paused_reason=f"Wartet bis {when}: {stage['role']}")


def wake_waiting() -> list[int]:
    """Resume every parked stage whose time has come; returns the task ids.
    No new approval and no budget gate: it continues a run that was already
    started (like an answer does), and the window it waited for may be short."""
    woken: list[int] = []
    current, now = datetime.now(BERLIN), _now()
    with _tx() as cx:
        rows = cx.execute(
            "SELECT s.id, s.task_id, s.seq, s.wait_until, s.summary FROM task_stages s JOIN tasks t ON t.id=s.task_id "
            "WHERE s.status='awaiting_input' AND s.wait_until IS NOT NULL AND t.status='plan_ready' "
            "ORDER BY t.prio ASC, s.wait_until ASC").fetchall()
        for r in rows:
            due = datetime.fromisoformat(r["wait_until"])
            if current < due or any(s["status"] == "running" for s in _stage_rows(cx, r["task_id"])):
                continue
            if current - due > timedelta(hours=WAIT_OVERDUE_HOURS):
                when = due.strftime("%d.%m.%Y %H:%M")
                _set_question(
                    cx, r["id"], now, f"Die Stufe hat ihren Zeitpunkt ({when} Uhr) verpasst. Soll sie jetzt weitermachen?",
                    [WAIT_OPTION_NOW],
                    ["Der Agent startet sofort und macht den Rest der Stufe. Sinnvoll, wenn das, was er vorhat, auch "
                     "jetzt noch passt. Soll er auf einen anderen Zeitpunkt warten, schreib ihm den als eigene Antwort."],
                    stage_result.with_summary(
                        f"Diese Stufe hat gewartet und sollte am {when} Uhr von selbst weitermachen. Sie wurde aber nicht "
                        "rechtzeitig gestartet, zum Beispiel weil die App nicht lief oder der Task zurückgelegt war. "
                        f"Inzwischen sind mehr als {WAIT_OVERDUE_HOURS} Stunden vorbei. Vielleicht passt der Moment nicht "
                        "mehr, auf den sie gewartet hat, deshalb startet sie nicht mehr von selbst. Ohne Antwort bleibt "
                        "der Task hier stehen.", r["summary"] or ""))
                _set_task(cx, r["task_id"], now, status="awaiting_input", paused_reason=None)
                continue
            _start_stage(
                cx, r["task_id"], dict(r), now, after_wait=True, pending_answer=_wait_over(current))
            woken.append(r["task_id"])
    return woken


def complete_stage(task_id: int, seq: int, attempt: int, output: str,
                   evidence: Optional[dict] = None) -> Optional[dict]:
    """Worker finished a stage. Parses the result and applies the gates.
    Returns None when the callback is stale (task not running, stage not
    running, or attempt mismatch after a stop/retry)."""
    from . import click_rules  # late: reads the project's config
    now = _now()
    found, wording, change = click_rules.in_task(task_id), click_rules.wording_in_task(task_id), click_rules.change_in_task(task_id)
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["status"] != "running":
            return None
        stage = _stage_row(cx, task_id, seq)
        if not stage or stage["status"] != "running" or int(stage["attempt"]) != int(attempt):
            return None
        res = stage_result.parse_stage_result(output or "", _finding_prefix(stage["role"]))
        role_id = stage["role"]
        gate = agent_roles.METRIC_GATES.get(role_id)
        rule = agent_roles.VARIANT_PENALTY.get(role_id)
        variants = 0
        if gate and rule:
            # Multiple testing: every backtest run in this task is one look at
            # the out-of-sample numbers; each extra one raises the bar.
            variants = int(cx.execute(
                "SELECT COUNT(*) FROM task_stages WHERE task_id=? AND role=? AND status='done'",
                (task_id, rule.count_role)).fetchone()[0])
            gate = agent_roles.raised_gate(gate, rule, variants)
        agent_metrics = dict(res.metrics)
        file_metrics: dict = {}
        if role_id in agent_roles.METRIC_FILES:
            ev = evidence or {}
            file_metrics = {k: float(v) for k, v in (ev.get("metrics") or {}).items()
                            if isinstance(v, (int, float))}
            if not gate or res.verdict != "pass":
                # Report only (no gate, or nothing for the gate to check):
                # computed numbers win for display, the verdict stands.
                res.metrics = {**agent_metrics, **file_metrics}
                if not file_metrics and res.verdict in ("pass", "fail"):
                    res.summary = (res.summary + " — Rohdaten nicht nachgerechnet: "
                                   + str(ev.get("error") or "keine Backtest-Dateien gemeldet")).strip(" —")
        if gate and res.verdict == "pass":
            failed: list[str] = []
            if role_id in agent_roles.METRIC_FILES:
                ev = evidence or {}
                if not file_metrics:
                    failed.append("Rohdaten: " + str(ev.get("error") or "keine Backtest-Dateien gemeldet")
                                  + " (docs/tasks/task-<id>/oos_equity.csv + oos_trades.csv)")
                res.metrics = agent_roles.worse_of(agent_metrics, file_metrics, gate)
            failed += agent_roles.check_metrics(res.metrics, gate)
            if failed:
                # Code, not the agent, decides: a pass that misses the
                # thresholds is a fail. Stable ids -> a repeat blocks.
                res.verdict = "fail"
                bar = f" (Variante {variants}, Hürden angehoben)" if variants > 1 and rule else ""
                res.findings = list(res.findings) + [
                    {"id": f"GATE-{c.split(' ', 1)[0].rstrip(':')}", "severity": "high",
                     "text": f"Kennzahl-Prüfung nicht bestanden{bar}: {c}", "resolved": False}
                    for c in failed
                ]
                res.summary = (res.summary + " — Kennzahl-Prüfung: " + "; ".join(failed)).strip(" —")
        _evidence_gate(res, stage, _stage_rows(cx, task_id), evidence)
        _suite_gate(res, evidence)
        _release_gate(res, stage, evidence, _stage_rows(cx, task_id))
        _services_gate(res, evidence)
        service_lock.ask(res, stage["role"] in agent_roles.CONFIRM_ROLES, task_id, (evidence or {}).get("along"))
        if res.unlock and stage["unlocked"]:       # asked about once more: closed until the new answer
            cx.execute("UPDATE task_stages SET unlocked_json=? WHERE id=?",
                       (json.dumps([n for n in stage["unlocked"] if n not in res.unlock]), stage["id"]))
        if res.verdict == "wait":
            _check_wait(stage, res)
        answers.note(res)
        if res.metrics:
            src = (f" (aus {evidence['file']} gerechnet; Auditor: "
                   + ", ".join(f"{k}={v:g}" for k, v in agent_metrics.items()) + ")"
                   if file_metrics and evidence and evidence.get("file") else "")
            res.summary = (res.summary + " — Kennzahlen: " + ", ".join(
                f"{k}={v:g}" for k, v in res.metrics.items()) + src).strip(" —")
        cost, metered, duration_ms, num_turns, tokens = _cost_from_jsonl(task_id, f"stage_{seq}")
        cx.execute(
            "UPDATE task_stages SET output=?, verdict=?, summary=?, findings_json=?, "
            "questions_json=?, options_json=?, ask_json=?, cost_usd=?, metered=?, duration_ms=?, num_turns=?, tokens=?, "
            "pending_answer=NULL, error=NULL, updated_at=? WHERE id=?",
            (
                output, res.verdict, res.summary, json.dumps(res.findings),
                json.dumps(res.questions), json.dumps(res.options), _res_ask(res), cost,
                int(metered), duration_ms, num_turns, tokens, now, stage["id"],
            ),
        )
        if res.verdict == "wait":
            _park_stage(cx, task_id, stage, res.wait_until, int(stage.get("wait_count") or 0) + 1, now)
            return _task_row(cx, task_id)
        if res.verdict == "needs_input":
            cx.execute(
                "UPDATE task_stages SET status='awaiting_input' WHERE id=?", (stage["id"],)
            )
            _set_task(cx, task_id, now, status="awaiting_input", last_busy_kind=None)
            return _task_row(cx, task_id)

        cx.execute(
            "UPDATE task_stages SET status='done', finished_at=? WHERE id=?", (now, stage["id"])
        )
        stages = _stage_rows(cx, task_id)
        plan = task["plan"]
        if found is not None and found != plan["found"] or wording != plan["wording"]:
            _set_task(cx, task_id, now, plan_json=json.dumps({
                **json.loads(task["plan_json"] or "{}"), "found": plan["found"] if found is None else found, "wording": wording}))

        def _block(reason: str) -> None:
            _set_task(cx, task_id, now, status="blocked", stop_reason=reason, last_busy_kind=None)

        if res.verdict == "blocked":
            _block(f"stage {seq} ({stage['role']}) reported blocked: {res.summary or 'no reason given'}")
            return _task_row(cx, task_id)

        # Budget: stages with a $ figure count (Claude always; Codex when the
        # worker has a price table). Unpriced stages show their tokens instead.
        if task["budget_usd"] is not None:
            spent = sum(float(s["cost_usd"] or 0.0) for s in stages if s["metered"])
            if spent > float(task["budget_usd"]):
                _block(f"budget exceeded: ${spent:.2f} metered > ${float(task['budget_usd']):.2f}")
                return _task_row(cx, task_id)

        if res.verdict == "fail":
            rounds = int(task["round_count"] or 0) + 1
            _set_task(cx, task_id, now, round_count=rounds)
            if rule and gate and rule.max_variants and variants >= rule.max_variants:
                _block(f"{variants} Varianten geprüft, keine hat das Audit bestanden — weitere "
                       "Versuche wären Anpassung an die Testdaten (multiple testing). Idee verwerfen "
                       "oder mit neuer Hypothese als eigenen Task starten.")
                return _task_row(cx, task_id)
            stuck = _stuck_findings(stage, res.findings, stages)
            if stuck:
                _block(f"{stage['role']} {STUCK_REASON}" + ", ".join(stuck))
                return _task_row(cx, task_id)
            if rounds > int(plan["max_rounds"]):
                _block(f"max_rounds exceeded: {rounds} failed stages > {plan['max_rounds']}")
                return _task_row(cx, task_id)
            # Re-gate: the orchestrator replaces the pending tail with
            # remediation + re-check stages.
            _set_task(cx, task_id, now, status="planning", last_busy_kind="plan")
            return _task_row(cx, task_id)

        # pass
        pending = [s for s in stages if s["status"] == "pending"]
        if not pending:
            _finish_or_regate(cx, task, stages, now)
            return _task_row(cx, task_id)
        _set_task(cx, task_id, now, status="plan_ready", last_busy_kind=None)
        if is_advisor(stage):
            _note_advised(cx, task_id, now, res.wording_only, res.in_users_favour)
        if _asked_to_check(stage):
            _note_checked(cx, task_id, now, change, res.deletes_right)
        _ask_advisor(cx, task_id, now)
        _checkup(cx, task_id, now, change)
        nxt = next(s for s in _stage_rows(cx, task_id) if s["status"] == "pending")
        _autopilot_next(cx, _task_row(cx, task_id), nxt, now)
        return _task_row(cx, task_id)


def fail_stage(task_id: int, seq: int, attempt: int, error: str) -> Optional[dict]:
    """Agent crashed / no output. Same staleness guard as complete_stage."""
    now = _now()
    err = (error or "").strip()[:4000]
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["status"] != "running":
            return None
        stage = _stage_row(cx, task_id, seq)
        if not stage or stage["status"] != "running" or int(stage["attempt"]) != int(attempt):
            return None
        if (stage["released_by"] == stage_result.BY_AUTOPILOT and err.startswith(stage_result.MERGED_ANEW)
                and _check_again(cx, task, stage, err, now)):
            return _task_row(cx, task_id)
        cx.execute(
            "UPDATE task_stages SET status='failed', error=?, finished_at=?, pending_answer=NULL, "
            "updated_at=? WHERE id=?",
            (err, now, now, stage["id"]),
        )
        _set_task(cx, task_id, now, status="failed", error=err)
    return get_task(task_id)


def budget_paused_tasks() -> list[dict]:
    """Tasks autopilot parked at plan_ready — budget or a wait period
    (resume candidates; resume_budget_paused re-checks both)."""
    with _connect() as cx:
        rows = cx.execute(
            "SELECT * FROM tasks WHERE status='plan_ready' AND paused_reason IS NOT NULL "
            "AND paused_reason <> '' ORDER BY prio ASC, updated_at ASC"
        ).fetchall()
        return [_row_to_dict(r) for r in rows]


def resume_budget_paused(task_id: int) -> Optional[dict]:
    """Start the next stage of a budget-paused task (the pacer said go).
    Re-checks autopilot rules; clears the pause either way."""
    now = _now()
    with _tx() as cx:
        task = _task_row(cx, task_id)
        if not task or task["status"] != "plan_ready" or not (task.get("paused_reason") or ""):
            return None
        stages = _stage_rows(cx, task_id)
        if any(s["status"] == "awaiting_input" and s.get("wait_until") for s in stages):
            return None  # a stage waits for a time: wake_waiting() resumes it
        if blocking_stage(stages) is not None or any(s["status"] == "running" for s in stages):
            _set_task(cx, task_id, now, paused_reason=None)
            return _task_row(cx, task_id)
        nxt = next((s for s in stages if s["status"] == "pending"), None)
        if nxt is None:
            _set_task(cx, task_id, now, paused_reason=None)
            return _task_row(cx, task_id)
        _autopilot_next(cx, task, nxt, now)
    return get_task(task_id)
