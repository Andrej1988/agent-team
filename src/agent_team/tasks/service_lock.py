"""Services that only the user's tap opens, for one release stage (docs/TASKS-V2.md).

A project whose Docker proxy refuses every agent to change some services (say,
bots that trade real money) names them in projects.yaml, in the user's words:

    locked: Bots mit echtem Geld

A release stage that has to change one ends with ``needs_input`` and
``"unlock": ["<container>", …]``. The app writes the answer that opens them
itself, so its text says what it does; only a tap on it counts, no text and no
agent's answer. As long as that stage runs, ``<data>/unlock/<project>.json``
names the open containers, and the proxy, which decides by its own list what is
locked at all, lets them through. Only the web app can write that folder (the
chat service has data/ read-only, workers do not mount it). The file runs out
by itself when the web app stops renewing it.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Optional

from .. import projects

log = logging.getLogger("agent_team.service_lock")

HOLD_S = 300.0          # how long the file holds without being renewed
RENEW_S = 60.0
MAX_S = 6 * 3600.0      # a run that takes longer asks again
MOST = 12
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,127}")
NO = "Nein, sie bleiben, wie sie sind"
_NO_DETAIL = "Die Sperre bleibt zu. Die Stufe macht ohne diese Dienste fertig, so weit es geht."


def names(raw: Any) -> list[str]:
    """Exact container names; one that is none makes the whole list void (the
    question must not open less or more than it says)."""
    if not isinstance(raw, list) or len(raw) > MOST or any(not isinstance(n, str) or not _NAME.fullmatch(n) for n in raw):
        return []
    return list(dict.fromkeys(raw))


def ask(res, release: bool) -> None:
    """Put the answer that opens ``res.unlock`` in front of the stage's own
    options, or drop the request where it means nothing."""
    label = projects.current().locked
    if res.verdict != "needs_input" or not release or not label:
        res.unlock = []
    if not res.unlock:
        return
    who = ", ".join(res.unlock)
    others = [(o, d) for o, d in zip(res.options, res.option_details or [""] * len(res.options))][:3] or [(NO, _NO_DETAIL)]
    res.options = [f"Freigeben: {who}", *(o for o, _ in others)]
    res.option_details = [f"Nur dieser Knopf öffnet die Sperre ({label}), und nur für diese Stufe: Sie darf dann genau das neu bauen, "
                          f"ersetzen und starten: {who}. Sobald sie fertig ist, ist wieder gesperrt.", *(d for _, d in others)]
    res.explained = bool(res.background and all(res.option_details))


def _path() -> Path:
    return projects.DATA_ROOT / "unlock" / f"{projects.current().id}.json"


def tick(now: Optional[float] = None) -> list[str]:
    """The file says what is open right now; returns those containers."""
    from . import autoclose  # late: it imports the database module, which imports this one
    from . import db as tasks_db
    if not projects.current().locked:
        return []
    now, path = time.time() if now is None else now, _path()
    opened = [{"task": s["task_id"], "stage": s["seq"], "containers": s["unlocked"]} for s in tasks_db.unlocked_stages()
              if now - (autoclose._when(s["started_at"]) or 0) < MAX_S]
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
        was, until = old["open"], float(old["until"])
    except (OSError, ValueError, LookupError, TypeError):
        was, until = None, 0.0
    if not opened:
        path.unlink(missing_ok=True)
    elif was != opened or until < now + HOLD_S - RENEW_S:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"until": now + HOLD_S, "open": opened}), encoding="utf-8")
        tmp.replace(path)
    if (was or []) != opened:
        log.info("%s: unlocked %s", projects.current().id, opened or "nothing any more")
    return [c for o in opened for c in o["containers"]]
