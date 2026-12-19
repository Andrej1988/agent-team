"""User pause of a task: own column, never mixed with the budget pacer's paused_reason."""

from __future__ import annotations

import pytest

from test_pipeline_backend import make_pipeline, run_and_complete, stage_text, _running


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from agent_team.tasks import db as tasks_db
    tasks_db._ensured.clear()
    monkeypatch.setattr(tasks_db, "DEFAULT_AUTOPILOT", "off")
    return tasks_db


def test_set_user_paused_roundtrip(db):
    t, _ = make_pipeline(db, ["quant"])
    assert t["user_paused_at"] is None
    on = db.set_user_paused(t["id"], True)
    assert on["user_paused_at"]
    assert db.get_task(t["id"])["user_paused_at"] == on["user_paused_at"]
    assert db.list_tasks("plan_ready")[0]["user_paused_at"] == on["user_paused_at"]
    assert db.set_user_paused(t["id"], False)["user_paused_at"] is None
    assert db.set_user_paused(99999, True) is None


def test_user_pause_keeps_status_and_paused_reason(db, monkeypatch):
    t, _ = make_pipeline(db, ["quant", "data-engineer"], autopilot="advise")
    db.request_next_stage(t["id"])
    st = _running(db, t["id"])[0]
    monkeypatch.setattr(db, "budget_gate", lambda: (False, "Wochenbudget voraus"))
    parked = db.complete_stage(t["id"], st["seq"], st["attempt"], stage_text("pass"))
    assert parked["status"] == "plan_ready" and parked["paused_reason"]
    after = db.set_user_paused(t["id"], True)
    assert after["status"] == parked["status"]
    assert after["paused_reason"] == parked["paused_reason"]
    assert after["updated_at"] == parked["updated_at"]


def test_resume_loop_ignores_user_pause(db, monkeypatch):
    t, _ = make_pipeline(db, ["quant", "data-engineer"], autopilot="advise")
    db.request_next_stage(t["id"])
    st = _running(db, t["id"])[0]
    monkeypatch.setattr(db, "budget_gate", lambda: (False, "voraus"))
    db.complete_stage(t["id"], st["seq"], st["attempt"], stage_text("pass"))
    paused = db.set_user_paused(t["id"], True)["user_paused_at"]
    monkeypatch.setattr(db, "budget_gate", lambda: (True, ""))
    db.resume_budget_paused(t["id"])
    after = db.get_task(t["id"])
    assert after["paused_reason"] is None
    assert after["user_paused_at"] == paused


def test_user_action_queued_while_paused(db):
    """db.answer_stage (what the UI's answer action calls) works as usual on a
    paused task, leaves user_paused_at set, and the worker still skips it."""
    from agent_team.worker import worker

    t, _ = make_pipeline(db, ["quant"])
    r = run_and_complete(db, t["id"], "needs_input", questions=["A or B?"])
    assert r["status"] == "awaiting_input"
    paused = db.set_user_paused(t["id"], True)["user_paused_at"]
    a = db.answer_stage(t["id"], 1, "B")
    assert a["status"] == "running"
    assert a["user_paused_at"] == paused
    assert worker._not_user_paused([a]) == []
    db.set_user_paused(t["id"], False)
    assert worker._not_user_paused([db.get_task(t["id"])]) != []
