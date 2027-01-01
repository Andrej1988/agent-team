"""Says so when the autopilot stands still (docs/TASKS-V2.md, "Stillstand").

A switch that is on says nothing about whether anything moves: a question
that nobody saw held up every other release, a lead that no longer ran closed
and started nothing, and the user found out by asking. So the web app looks
every half hour (app.release_loop) and says what stands still and why, once a
day per reason. Whatever waits for the user anyway has its own card and is
none of this.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any, Optional

import yaml

from .. import projects
from . import autoclose, autorelease, autostart, mirror
from . import db as tasks_db

log = logging.getLogger("agent_team.standstill")

RELEASE_S = 3 * 3600.0      # a release that may start does so within minutes
START_S = 24 * 3600.0
AGAIN_S = 24 * 3600.0       # between two messages of one kind
LOOK_GAP_S = 2 * 3600.0
EVENT = "stuck"


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.0f} Stunden"


def _lead_state() -> tuple[dict, dict]:
    """The lead in the team's scouts and what its worker noted; raises when there is none."""
    p = projects.current()
    team = yaml.safe_load((p.team_dir / "team.yaml").read_text(encoding="utf-8")) or {}
    lead = next(s for s in team.get("scouts") or [] if s.get("lead") and s.get("id"))
    return lead, json.loads((p.control_dir / "scouts" / f"{lead['id']}.json").read_text(encoding="utf-8"))


_NO_LEAD = (OSError, ValueError, TypeError, KeyError, AttributeError, StopIteration)


def _lead(now: float) -> Optional[dict]:
    """The lead's daily run is overdue: it closes and starts, nobody else does."""
    try:
        lead, state = _lead_state()
        last, every = float(state["last_run"]), float(lead.get("every_hours") or 24) * 3600
    except _NO_LEAD:
        return None     # no lead, or one that never ran
    if now - last < 1.5 * every:
        return None
    ok, budget = tasks_db.budget_gate()
    why = f" Budget: {budget}." if not ok else f" Letzter Fehler: {str(state['last_error'])[:300]}." if state.get("last_error") else ""
    return {"title": "Der Lead läuft nicht mehr",
            "text": f"Sein letzter ganzer Lauf war am {datetime.fromtimestamp(last):%d.%m. um %H:%M}.{why} Solange er nicht läuft, "
                    "schließt der Autopilot nichts ab und startet nichts."}


def _moved(task: dict) -> float:
    """When the release ahead of this one started; 0 = that one stands still
    itself, with a question or until a time. With none ahead: when the
    releases last moved or were switched on."""
    if ahead := tasks_db.release_open(task.get("repos") or []):
        return autoclose._when(ahead["since"]) or 0.0
    return max((float(r.get("ts") or 0) for r in autoclose.audit() if str(r.get("event")).startswith("releas")), default=0.0)


def _releases(now: float) -> Optional[dict]:
    """A finished task that may go live by itself and does not."""
    if not autorelease.load():
        return None
    for row in tasks_db.list_tasks("plan_ready"):
        task, stages = tasks_db.get_task(row["id"]), tasks_db.list_stages(row["id"])
        since = autoclose._when((task or {}).get("updated_at"))
        if since is None or now - max(since, _moved(task)) < RELEASE_S or not autorelease.pending(task, stages, now):
            continue
        why = autorelease.held(task) or autorelease._limit(autoclose.audit(), now) or "einen Grund finde ich nicht"
        return {"title": f"Rollout von #{task['id']} kommt nicht voran", "task": task["id"],
                "text": f"„{task['title']}“ ist fertig geprüft und wartet seit {_hours(now - since)}: {why}."}
    return None


def _held_since(held: bool, now: float) -> float:
    """Since when a limit was there at every look. One look without it, or some
    hours without a look, and the time starts anew: the pacer pauses now and then."""
    path = autoclose.root() / "standstill.json"
    if not held:
        path.unlink(missing_ok=True)
        return now
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
        since = float(old["since"]) if now - float(old["seen"]) < LOOK_GAP_S else now
    except (OSError, ValueError, TypeError, KeyError):
        since = now
    path.write_text(json.dumps({"since": since, "seen": now}), encoding="utf-8")
    return since


def _turned_down(card: dict) -> bool:
    """The lead looked at the card as it is now and left it: its judgement, no standstill."""
    try:
        at, _, answered = _lead_state()[1]["card_looks"][str(card["id"])]
    except _NO_LEAD:
        return False
    return bool(answered) and at == str(card.get("updated_at"))


def _starts(now: float) -> Optional[dict]:
    """Ideas that may start, and a limit that has held them back all day."""
    found = autostart.open_cards() if autostart.load() else {"cards": [], "limits": []}
    if (now - _held_since(bool(found["limits"]), now) < START_S
            or any(r.get("event") == "started" and now - float(r.get("ts") or 0) < START_S for r in autoclose.audit())):
        return None
    old = [c for c in found["cards"] if now - (autoclose._when(c.get("proposed_at")) or now) >= START_S and not _turned_down(c)]
    if not old:
        return None
    return {"title": "Der Autopilot startet nichts mehr",
            "text": f"{len(old)} Vorschläge dürften von selbst starten und warten länger als einen Tag, zum Beispiel "
                    f"#{old[0]['id']} „{old[0]['title']}“. Der Grund: {found['limits'][0]}."}


def tick(now: Optional[float] = None) -> list[str]:
    """One look at the current project; the kinds it said something about."""
    now = time.time() if now is None else now
    lead = projects.lead_channel(projects.current().id)
    if lead is None or not autoclose.load_config()["on"]:
        return []
    said = []
    for kind, look in (("lead", _lead), ("release", _releases), ("start", _starts)):
        try:
            found: Optional[dict[str, Any]] = look(now)
        except Exception:  # noqa: BLE001 — one look must not cost the others
            log.exception("standstill: %s", kind)
            continue
        if not found or any(r.get("event") == EVENT and r.get("kind") == kind and now - float(r.get("ts") or 0) < AGAIN_S
                            for r in autoclose.audit()):
            continue
        task = {"task": found["task"]} if "task" in found else {}
        if mirror._post(lead.id, "alert", {
                "title": f"Autopilot steht still: {found['title']}"[:200], "text": found["text"], "source": "autopilot",
                "level": "important", **({"buttons": autorelease._goto(found["task"])} if task else {})}):
            autoclose.record(EVENT, kind=kind, title=found["title"], why=found["text"][:300], **task)
            said.append(kind)
    return said
