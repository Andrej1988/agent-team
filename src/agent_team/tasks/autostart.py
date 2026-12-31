"""Lead autopilot, fourth part — starts ideas that are clearly needed
(docs/TASKS-V2.md). Own switch, which needs the autopilot's.

The lead nominates one of its recommendations, or in the small run a follow-up it
just made (``POST …/tasks/<id>/autostart``);
as in ``autoclose.py`` every agent could call that route, so the web app decides
from what it knows and what it cannot read counts as "no" (``refusals``). A
refusal is no loss: the idea becomes the usual card with "Freigeben & starten",
a follow-up stays an idea for the daily run. The lead also goes through the
cards already in the lead chat, as the user would (``open_cards``): a card is
no decision of the user's, only closing, parking or merging it is.

Never a task that grew out of strangers' words (``origin``, tasks/db.py): its text
could be written to be started. No route changes that mark. Nor one with a similar
title: an agent may have copied the words without the mark.

A start is what the user's tap does, no more: planner, then the stages in the
task's own branch. Release stages, questions and "Übernehmen" stay the user's.
Tasks started here also never enter a live repo without a click, even when a
later plan adds one (``self_started``, tasks/db.py).

When the user stops, closes, parks or deletes such a task, the switch goes off.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from typing import Any, Optional

from .. import complexity, projects
from . import agent_roles, autoclose, autorelease, mirror, red_lines, similar
from . import db as tasks_db

DAY_S = 24 * 3600.0
MAX_RUNNING = 2
AGENT_MADE = ("(Vorschlag des Scouts", "(Folge-Task von #")   # what the lead and the scouts put into the details
BUSY = ("refining", "planning", "running")

_MONTHS = ("jan", "feb", "mär", "apr", "mai", "jun", "jul", "aug", "sep", "okt", "nov", "dez")
_DAY = r"\b(?P<d>\d{1,2})\.\s?(?P<m>\d{1,2}(?=\.)|(?:" + "|".join(_MONTHS) + r")[a-zä]*)\.?(?:\s?(?P<y>20\d\d))?"
# What the date is for: a look on that day, not since when a price is wrong.
_LOOK = r"[^.,:;]{0,60}?\b(?:\w*prüfen|nachsehen|ansehen|anschauen|kontrollieren|auswerten|messen|löschen|entfernen)\b"
_ON_DATE = re.compile(_DAY + r"(?:" + _LOOK + r"|\s*:)", re.I)


def load() -> bool:
    cfg = autoclose.load_config()
    return cfg["on"] and cfg["start"]


def _started(rows: list[dict]) -> list[dict]:
    """The "starting" records that were not taken back, oldest first."""
    out: list[dict] = []
    for r in rows:
        if r.get("event") == "starting":
            out.append(r)
        elif r.get("event") == "start_failed":
            out = [x for x in out if x.get("task") != r.get("task")]
    return out


def levels() -> tuple[str, ...]:
    """The efforts it may start here, up to the project's highest."""
    return complexity.LEVELS[:complexity.LEVELS.index(projects.current().autopilot_max_level) + 1]


def limits(rows: list[dict], now: Optional[float] = None) -> list[str]:
    now = time.time() if now is None else now
    ours = _started(rows)
    per_day = projects.current().autopilot_max_per_day
    if sum(now - float(r.get("ts") or 0) < DAY_S for r in ours) >= per_day:
        return [f"schon {per_day} Starts in 24 Stunden"]
    busy = [t for t in (tasks_db.get_task(i) for i in {r["task"] for r in ours}) if t and t["status"] in BUSY]
    if len(busy) >= MAX_RUNNING:
        return [f"es laufen schon {MAX_RUNNING} selbst gestartete Tasks"]
    ok, why = tasks_db.budget_gate()
    return [] if ok else [f"Budget: {why}"]


def _ahead(d: str, m: str, y: str, today: dt.date) -> bool:
    month = int(m) if m.isdigit() else _MONTHS.index(m[:3].lower()) + 1
    for year in ([int(y)] if y else [today.year - 1, today.year, today.year + 1]):
        try:
            days = (dt.date(year, month, int(d)) - today).days
        except ValueError:
            continue
        if days > 0 and (y or days <= 183):
            return True
    return False


def _dated(title: str, today: Optional[dt.date] = None) -> bool:
    """Does the title name a day still to come as the time to do it ("Ab 7.
    Januar prüfen", "Nach dem 31.03.: …")? Without a year, the nearest such day
    counts. Any other date ("Preise ab 28.12. falsch") says nothing about when;
    that is the lead's ``later``."""
    today = today or dt.date.today()
    return any(_ahead(*m.group("d", "m"), m.group("y") or "", today) for m in _ON_DATE.finditer(_iso(title)))


def _iso(text: str) -> str:
    return re.sub(r"\b(20\d\d)-(\d\d)-(\d\d)", r"\3.\2.\1", text)


def refusals(task: dict, note: str, level: Any, touches: Any, same_topic: Any, question: Any,
             later: Any) -> list[str]:
    """Why this start stays the user's click. ``level`` is the lead's estimate;
    the user's own wins."""
    tid = task["id"]
    if task["status"] not in ("new", "refined") or task.get("mode") == "pipeline" or tasks_db.list_stages(tid):
        return ["der Task ist keine neue Idee mehr"]
    out = []
    if task.get("origin") == tasks_db.OUTSIDE:
        out.append("kommt aus Nutzer-Feedback")
    elif near := similar.find(task["title"], [t for t in tasks_db.recent_tasks(similar.DAYS)
                                              if t.get("origin") == tasks_db.OUTSIDE]):
        out.append(f"ähnelt #{near[0]['id']} aus Nutzer-Feedback")
    if any(r.get("event") == "users_no" and r.get("task") == tid for r in autoclose.audit()):
        out.append("du hattest ihn schon weggelegt")
    # Also where a project has no live repos (_repo_refusals asks nothing then).
    if not task.get("repos") or None in [agent_roles.current().normalise_repo(r) for r in task["repos"]]:
        out.append("betroffene Repos unbekannt")
    else:
        out += autoclose._repo_refusals(task)
        click, unknown = agent_roles.current().click_repos()
        if hit := sorted(click & {agent_roles.current().normalise_repo(r) for r in task["repos"]}):
            out.append(f"Repo nur mit deinem Klick: {', '.join(hit)}")
        if unknown:
            out.append(f"autopilot.click_repos nennt unbekannte Repos: {', '.join(unknown)}")
    if task.get("complexity_by") == "user":
        level = task.get("complexity")
    lv = complexity.normalize(level)
    if lv not in levels():
        out.append(f"Aufwand {complexity.LABEL[lv] if lv else 'unbekannt'}")
    if question is not False:
        out.append("es gibt noch eine Frage an dich")
    if later is not False or _dated(task["title"]):
        out.append("er ist erst später dran")
    if not isinstance(touches, list) or any(t not in red_lines.TOUCHES for t in touches):
        out.append("unklar, was der Task berührt")
        touches = []
    # "erase" is looked at before it goes live (db._checkup), building it harms nobody.
    hit = (set(touches) - {"erase", *projects.current().autopilot_allow}) | red_lines.words(task["title"], note, autoclose.only_paper(task))
    if hit:
        out.append("betrifft: " + ", ".join(sorted(red_lines.TOUCHES[t] for t in hit)))
    active = [t for t in tasks_db.list_tasks() if t["id"] != tid and (
        t["status"] in BUSY or t["status"] in ("plan_ready", "awaiting_input", "blocked", "failed", "limit_reached"))]
    if not isinstance(same_topic, list):
        out.append("unklar, ob schon etwas zum selben Thema läuft")
    elif same_topic or (near := similar.find(task["title"], active)):
        ids = same_topic or [t["id"] for t in near]
        out.append("zum selben Thema gibt es schon " + ", ".join(f"#{i}" for i in ids[:3]))
    return out


def open_cards() -> dict:
    """The ideas with a card in the lead chat, for the lead to go through:
    ``cards`` may start if it agrees, ``kept`` cannot whatever it says.
    ``ideas``: urgent ones (prio 1) of agents without a card yet, so that they
    do not wait for the daily run; those that cannot start are its business."""
    limit = limits(autoclose.audit())
    cards, kept, ideas = [], [], []
    for t in tasks_db.list_tasks():
        if t["status"] not in ("new", "refined") or not (t.get("proposed_at") or t.get("prio") == 1):
            continue
        t = tasks_db.get_task(t["id"])
        idea = bool(t) and not t.get("proposed_at")
        if not t or (idea and not any(m in (t.get("details") or "") for m in AGENT_MADE)):
            continue
        # The lead's own part of the checks answered as well as it could.
        why = refusals(t, "", "medium", [], [], False, False)
        if why and idea:
            continue
        if why:
            kept.append({**{k: t[k] for k in ("id", "title", "updated_at")}, "reasons": why})
        else:
            (ideas if idea else cards).append({k: t.get(k) for k in ("id", "title", "status", "prio", "details", "refined_spec", "repos",
                                                "lead_note", "complexity", "updated_at", "proposed_at")})
    return {"on": load(), "limits": limit, "cards": cards, "kept": kept, "ideas": ideas}


def card(task: dict, note: str, models: str) -> dict:
    stays = ("Rückfragen bleiben bei dir, und der Rollout auch, wenn eine Prüfung dagegen spricht."
             if autorelease.load() else "Rückfragen und der Rollout bleiben bei dir.")
    return {"title": f"Selbst gestartet: #{task['id']} {task['title']}"[:200], "source": "autopilot", "level": "info",
            "text": f"{note}{models}\n\n{stays} "
                    "Stoppst du den Task, startet der Autopilot keine weiteren mehr.",
            "buttons": [[{"label": "Task stoppen", "data": f"stop:{task['id']}",
                          "confirm": "Task stoppen? Der Autopilot startet dann keine weiteren Tasks mehr."},
                         {"label": "Zum Task", "data": f"goto:{task['id']}"}]]}


def _say_off(what: str, task: dict, why: str) -> None:
    if lead := projects.lead_channel(projects.current().id):
        mirror._post(lead.id, "alert", {
            "title": f"{what} ist jetzt aus", "source": "autopilot", "level": "important",
            "text": f"Du hast #{task['id']} „{task['title']}“ beendet, {why} War das nicht so gemeint, schalte es oben in diesem Chat "
                    "beim Autopiloten wieder ein."})


def users_no(task: Optional[dict], ticked: bool = False) -> None:
    """The user stopped, closed, merged, parked or deleted ``task`` (as it was
    before), or ticked it off (``ticked``: ends only one that got stuck).
    Never makes that step fail."""
    try:
        if not task or task["status"] in ("done", "closed", "backlog"):
            return
        autoclose.record("users_no", task=task["id"])   # an idea put away: never by itself any more
        if ticked and task["status"] not in ("blocked", "failed", "limit_reached"):
            return
        if task.get("self_started") and autoclose.load_config()["start"]:
            autoclose.set_start(False, f"aus, weil du #{task['id']} beendet hast")
            _say_off("Selbst starten", task, "den er selbst gestartet hatte. Neue Tasks startet er deshalb nicht mehr.")
        if autorelease.running(task["id"]) and autoclose.load_config()["release"]:
            autoclose.set_release(False, f"aus, weil du #{task['id']} beim Ausrollen beendet hast")
            _say_off("Selbst ausrollen", task, "während er ihn ausgerollt hat. Fertige Tasks warten deshalb auf dich.")
    except Exception:  # noqa: BLE001 — a note about the user's tap, not the tap
        pass


def status(cfg: dict, rows: list[dict]) -> dict:
    recent = [r for r in _started(rows) if time.time() - float(r.get("ts") or 0) < DAY_S]
    return {"on": cfg["on"] and cfg["start"], "note": cfg["start_note"], "today": len(recent),
            "per_day": projects.current().autopilot_max_per_day, "running": MAX_RUNNING, "max_level": levels()[-1],
            "live_data": "live_data" in projects.current().autopilot_allow}
