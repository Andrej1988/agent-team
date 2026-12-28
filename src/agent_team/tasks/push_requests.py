"""Notes for a push of what went live (docs/TASKS-V2.md).

Agents have no credentials for the remote and get none. Where projects.yaml
says ``push_released: true``, the web app writes one note per finished task
whose branch is in the live checkout and, where there was something to deploy,
released: repo, branch and commit. A job of the deployment, outside the
containers, reads the notes and pushes; it moves each one to ``done/``.

The notes lie in ``<data>/push/<project>/``, which only the web app can write
(the chat service has data/ read-only, workers do not mount it). What they
name comes from the worker's folder, so the job must check it against the
repos it knows and never push anything but a fast-forward.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Optional

from .. import projects
from . import autoclose, mirror
from . import db as tasks_db

FRESH_S = 3 * 24 * 3600.0     # an older apply is not looked at any more
_APPLIED = re.compile(r"(?P<repo>[\w.-]+) → (?P<branch>[\w./-]+) (?P<commit>[0-9a-f]{7,40})")


def root() -> Path:
    return projects.DATA_ROOT / "push" / projects.current().id


def _note(task: dict, st: dict) -> Optional[dict]:
    rows = [_APPLIED.fullmatch(str(x)) for x in st["applied"]]
    if not rows or None in rows:
        return None     # a pull request, or a form nobody could check
    return {"task": task["id"], "title": task["title"], "applied_at": st["applied_at"],
            "repos": [m.groupdict() for m in rows]}


def tick(now: Optional[float] = None) -> list[int]:
    """One round for the current project; returns the tasks noted now."""
    if not projects.current().push_released:
        return []
    now = time.time() if now is None else now
    out = []
    for row in tasks_db.list_tasks(status="done"):
        if row.get("status") != "done":
            continue
        tid = row["id"]
        st = mirror.worktree_state(tid) or {}
        at = autoclose._when(st.get("applied_at"))
        if not isinstance(st.get("applied"), list) or at is None or now - at > FRESH_S:
            continue
        name = f"{tid}-{hashlib.sha1(str(st['applied_at']).encode()).hexdigest()[:10]}.json"
        if (root() / name).exists() or (root() / "done" / name).exists():
            continue
        # Merged, and released after that or nothing to deploy: as for closing a task.
        if autoclose._branch_refusals(tid, tasks_db.list_stages(tid)):
            continue
        note = _note(row, st)
        if note is None:
            continue
        root().mkdir(parents=True, exist_ok=True)
        tmp = root() / f".{name}.tmp"
        tmp.write_text(json.dumps(note, ensure_ascii=False), encoding="utf-8")
        tmp.replace(root() / name)
        out.append(tid)
    return out
