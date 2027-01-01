"""The autopilot says when it stands still, once a day per reason."""

from __future__ import annotations

import json
import time

import pytest

from agent_team import projects
from agent_team.tasks import autoclose, autorelease, autostart, db, standstill
from test_autoclose import env, iso, sql  # noqa: F401
from test_autorelease import on, ready  # noqa: F401

DAY = 86400.0


@pytest.fixture()
def lead(on, monkeypatch, tmp_path):  # noqa: F811
    """A lead that ran an hour ago."""
    p = projects.current()
    object.__setattr__(p, "team_dir", tmp_path / "team")
    (tmp_path / "team").mkdir()
    (tmp_path / "team" / "team.yaml").write_text("scouts: [{id: qa}, {id: chief, lead: true, every_hours: 24}]")

    def ran(hours, **state):
        f = p.control_dir / "scouts" / "chief.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"last_run": time.time() - hours * 3600, **state}))
    on.ran = ran
    ran(1)
    return on


def test_all_is_well(lead):
    assert standstill.tick() == [] and not lead.posts


def test_the_lead_stopped_running(lead):
    lead.ran(35)
    assert standstill.tick() == []
    lead.ran(40, last_error="not logged in")
    assert standstill.tick() == ["lead"]
    assert "not logged in" in lead.posts[-1]["text"] and lead.posts[-1]["level"] == "important"
    assert standstill.tick() == [] and len(lead.posts) == 1       # once a day
    assert standstill.tick(time.time() + DAY + 60) == ["lead"]
    assert autoclose.status()["log"][0]["event"] == "stuck"


def test_nothing_is_said_while_it_is_off(lead):
    lead.ran(40)
    autoclose.set_on(False)
    assert standstill.tick() == []


def test_a_message_that_does_not_arrive_is_tried_again(lead):
    lead.ran(40)
    lead.chat_up = False
    assert standstill.tick() == []
    lead.chat_up = True
    assert standstill.tick() == ["lead"]


def test_a_release_that_does_not_start(lead):
    asks = ready()
    autorelease.tick()
    question = '# Stage result\n```json\n{"verdict": "needs_input", "summary": "x", "questions": ["Neu starten?"], "options": ["Ja"]}\n```'
    db.complete_stage(asks, 3, 1, question, {"release": {"ok": True, "text": ""}})
    held = ready("Suche leer")
    assert standstill.tick() == []        # two hours are no standstill
    sql("UPDATE tasks SET updated_at=? WHERE id=?", iso(4), held)
    assert standstill.tick() == ["release"]
    said = lead.posts[-1]
    assert f"#{held}" in said["title"] and f"#{asks} wartet auf deine Antwort" in said["text"]
    assert said["buttons"][0][0]["data"] == f"goto:{held}"
    autoclose.set_release(False)
    assert standstill._releases(time.time() + 2 * DAY) is None


def test_a_release_behind_one_that_runs_is_in_the_queue(lead):
    first, second = ready(), ready("Suche leer")
    sql("UPDATE tasks SET updated_at=? WHERE id IN (?, ?)", iso(4), first, second)
    now = autorelease.tick()
    assert now in (first, second) and standstill.tick() == []
    sql("UPDATE task_stages SET started_at=? WHERE task_id=? AND status='running'", iso(4), now)
    assert standstill.tick() == ["release"] and f"#{now} ist noch nicht fertig" in lead.posts[-1]["text"]


def test_ideas_that_a_limit_holds_back(lead, monkeypatch):
    autoclose.set_start(True)
    tid = db.create_task("Preise fehlen", "d", 2, ["demo-monitoring"])["id"]
    sql("UPDATE tasks SET proposed_at=? WHERE id=?", iso(30), tid)
    assert [c["id"] for c in autostart.open_cards()["cards"]] == [tid]
    now, budget = time.time(), {"no": ""}
    lead.ran(-100)                        # its own run is another matter
    monkeypatch.setattr(db, "budget_gate", lambda: (not budget["no"], budget["no"]))

    def looks(hours, start=now):
        """What was said in that time; the app looks every half hour."""
        return [(kind, i / 2) for i in range(int(hours * 2) + 1) for kind in standstill.tick(start + i * 1800)]
    assert looks(1) == []                 # no limit: the lead left it, that is its judgement
    budget["no"] = "Woche zu 95 % verbraucht"
    assert looks(23) == []                # the pacer pauses now and then
    budget["no"] = ""
    assert looks(0, now + 23.5 * 3600) == []
    budget["no"] = "Woche zu 95 % verbraucht"
    assert looks(20, now + 24 * 3600) == []                   # counted anew
    assert looks(0, now + 60 * 3600) == []                    # nobody looked for hours: what was in between is not known
    assert looks(23.5, now + 60.5 * 3600) == [("start", 23.5)]
    assert "95 %" in lead.posts[-1]["text"] and f"#{tid}" in lead.posts[-1]["text"]


def test_an_idea_that_the_lead_turned_down_is_none_of_it(lead, monkeypatch):
    autoclose.set_start(True)
    monkeypatch.setattr(db, "budget_gate", lambda: (False, "Woche zu 95 % verbraucht"))
    monkeypatch.setattr(standstill, "_held_since", lambda held, now: now - 2 * DAY)
    tid = db.create_task("Preise fehlen", "d", 2, ["demo-monitoring"])["id"]
    sql("UPDATE tasks SET proposed_at=? WHERE id=?", iso(30), tid)
    at = db.get_task(tid)["updated_at"]
    for look, said in (([at, 1, True], []), ([at, 1, False], ["start"]), (["2026-01-01T00:00:00", 1, True], ["start"])):
        lead.ran(1, card_looks={str(tid): look})
        (autoclose.root() / "audit.jsonl").unlink(missing_ok=True)
        assert standstill.tick() == said, look
    autoclose.record("started", task=99)
    assert standstill._starts(time.time()) is None


def test_after_the_switch_the_releases_get_their_time(lead):
    tid = ready()
    sql("UPDATE tasks SET updated_at=? WHERE id=?", iso(10), tid)
    autoclose.set_release(False)
    autoclose.set_release(True)
    assert standstill.tick() == []        # it waited ten hours for the user, and a minute for the autopilot
    lead.ran(-24)
    assert standstill.tick(time.time() + 4 * 3600) == ["release"] and f"#{tid}" in lead.posts[-1]["title"]


def test_a_switch_that_the_user_turned_off_by_stopping_a_task(lead):
    autoclose.set_start(True)
    tid = ready()
    autostart.users_no(db.get_task(tid))
    assert not autoclose.load_config()["start"] and lead.posts[-1]["title"] == "Selbst starten ist jetzt aus"
    other = ready("Suche leer")
    assert autorelease.tick() in (tid, other)
    now = next(t for t in (tid, other) if autorelease.running(t))
    autostart.users_no(db.get_task(now))
    assert lead.posts[-1]["title"] == "Selbst ausrollen ist jetzt aus" and f"#{now}" in lead.posts[-1]["text"]
