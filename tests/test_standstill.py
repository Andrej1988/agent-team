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


def test_ideas_that_a_limit_holds_back(lead, monkeypatch):
    autoclose.set_start(True)
    tid = db.create_task("Preise fehlen", "d", 2, ["demo-monitoring"])["id"]
    sql("UPDATE tasks SET proposed_at=? WHERE id=?", iso(30), tid)
    assert [c["id"] for c in autostart.open_cards()["cards"]] == [tid]
    assert standstill.tick() == []        # the lead looked at it and left it: its judgement
    monkeypatch.setattr(db, "budget_gate", lambda: (False, "Woche zu 95 % verbraucht"))
    assert standstill.tick() == ["start"] and "95 %" in lead.posts[-1]["text"] and f"#{tid}" in lead.posts[-1]["text"]
    autoclose.record("started", task=99)
    assert standstill.tick(time.time() + DAY - 60) == []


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
