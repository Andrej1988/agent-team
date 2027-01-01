"""Services that only the user's tap opens, for one release stage (docs/TASKS-V2.md).

A project whose Docker proxy refuses every agent to change some services (say,
bots that trade real money) names them in projects.yaml, in the user's words:

    locked: Bots mit echtem Geld

A release stage that has to change one ends with ``needs_input`` and
``"unlock": ["<container>", …]``. The app writes both answers itself, so their
text says what they do; only a tap on the first one counts, no text and no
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
from datetime import datetime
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
_NO_DETAIL = ("Die Sperre bleibt zu. Die Stufe macht ohne diese Dienste fertig, so weit es geht. Soll es erst später sein, schreib "
              "das als eigene Antwort.")


def names(raw: Any) -> list[str]:
    """Exact container names; one that is none makes the whole list void (the
    question must not open less or more than it says)."""
    if not isinstance(raw, list) or len(raw) > MOST or any(not isinstance(n, str) or not _NAME.fullmatch(n) for n in raw):
        return []
    return list(dict.fromkeys(raw))


def _coming(along: Any, task_id: int, room: int = 2400) -> str:
    """For the card: everything that a new build brings into these services
    (worker/affected.along), by task. Changes that nobody had approved for real
    money got there with the rollout of a later task (#571). What does not fit
    into ``room`` characters is counted, never cut off."""
    from . import db as tasks_db  # late: it imports this module
    unclear = "Was mit dem Neubau sonst noch mitkommt, ließ sich nicht feststellen"
    if not isinstance(along, dict) or not isinstance(along.get("commits"), list) or not (along.get("since") or along.get("unknown")):
        return f"{unclear}. Frag im Zweifel im Task-Chat nach, bevor du freigibst."
    tasks, other = {}, []
    for c in along["commits"]:
        if m := re.match(r"Task #(\d+)\b", str(c.get("subject"))):
            tasks.setdefault(int(m.group(1)), None)
        else:
            other.append(f"- ohne Task: {c.get('subject')} ({c.get('repo')})")
    rows = []
    for tid in sorted(tasks, key=lambda t: (t != task_id, -t)):
        t = tasks_db.get_task(tid)
        rows.append(f"- #{tid} {t['title'][:120] if t else ''}" + (" (dieser Task)" if tid == task_id else ""))
    rows += other
    out = [f"{unclear} für: {', '.join(map(str, along['unknown']))}."] if along.get("unknown") else []
    if along.get("since"):
        when = f"{datetime.fromisoformat(along['since']).astimezone():%d.%m. um %H:%M}"
        if not rows:
            out.append(f"Was mitkommt: Seit dem letzten Bau am {when} hat sich am Code dieser Dienste nichts geändert.")
        else:
            out.append(f"Was mitkommt: Ein Neubau nimmt alles auf, was seit dem letzten Bau am {when} in den Code dieser Dienste kam, "
                       "nicht nur diesen Task:")
            room -= len("\n\n".join(out)) + len("\n- … und 999 weitere")
            shown = 0
            for row in rows[:20]:
                if (room := room - len(row) - 1) < 0:
                    break
                shown += 1
            out[-1] = "\n".join([out[-1], *rows[:shown], *([f"- … und {len(rows) - shown} weitere"] if shown < len(rows) else [])])
    return "\n\n".join(out)


def ask(res, release: bool, task_id: int = 0, along: Any = None) -> None:
    """The two answers to a question for ``res.unlock``: opening it or not. The
    stage's own options go away: "Ja, jetzt freigeben" among them opened
    nothing and looked as if it did (#590). Drops the request where it means
    nothing."""
    label = projects.current().locked
    if res.verdict != "needs_input" or not release or not label:
        res.unlock = []
    if not res.unlock:
        return
    who = ", ".join(res.unlock)
    said = res.background if len(res.background) <= 2500 else res.background[:2500].rstrip() + " …"
    res.background = "\n\n".join(x for x in (said, _coming(along, task_id)) if x)
    res.options, res.option_steps = [f"Freigeben: {who}", NO], []
    res.option_details = [f"Öffnet die Sperre ({label}), und nur für diese Stufe: Sie darf dann genau das neu bauen, ersetzen und "
                          f"starten: {who}. Sobald sie fertig ist, ist wieder gesperrt.", _NO_DETAIL]
    res.explained = bool(said and all(res.option_details))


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
