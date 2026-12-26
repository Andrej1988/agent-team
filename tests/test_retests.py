"""Lead autopilot: a test run that was cut off is measured again, nothing else is."""

from __future__ import annotations

import json
import time

import pytest

from agent_team import projects, triggers
from agent_team.chat import log as chatlog
from agent_team.tasks import autoclose, db, mirror, retests, stage_result
from test_autoclose import chan, env, finished, iso, say, sql, stage, state  # noqa: F401

H = 3600.0


@pytest.fixture()
def auto(env, monkeypatch):  # noqa: F811
    env.posts, env.chat_up, env.room = [], True, True
    monkeypatch.setattr(mirror, "_post", lambda ch, path, body: env.chat_up and (env.posts.append((ch, body)) or True))
    monkeypatch.setattr(retests, "room", lambda: env.room)
    return env


def measure(hours=1.0):
    tid = finished()
    sql("UPDATE tasks SET status='awaiting_input' WHERE id=?", tid)
    stage(tid, 1, status="awaiting_input", verdict="needs_input", updated_at=iso(hours), attempt=1,
          options_json=json.dumps([stage_result.RETEST_OPTION]))
    stage(tid, 2, status="pending")
    stage(tid, 3, status="pending")
    return tid


def limit(hours=1.0, ids="TESTS-ZEITLIMIT-app"):
    tid = finished()
    sql("UPDATE tasks SET status='blocked', updated_at=?, stop_reason=? WHERE id=?", iso(hours),
        f"implementation-engineer {db.STUCK_REASON}{ids}", tid)
    stage(tid, 1, verdict="fail", findings_json=json.dumps(
        [{"id": i, "severity": "high", "text": "x", "resolved": False} for i in ids.split(", ")]))
    stage(tid, 2, status="pending")
    stage(tid, 3, status="pending")
    return tid


def apply(hours=1.0, tapped=True):
    """Done three hours ago, tapped 1.5 h before now, cut off later."""
    tid = finished()
    if tapped:
        autoclose.record("apply_tap", task=tid)
        rows = autoclose.audit()
        rows[-1]["ts"] = time.time() - (hours + 0.5) * H
        (autoclose.root() / "audit.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    state(tid, pending=True, applied=None, apply_failed={"at": iso(hours), "kind": "unmeasured"})
    return tid


def trigger(tid):
    return triggers.web_dir(projects.current()) / "worktrees" / f"{tid}.apply"


def tries(tid):
    return [r["n"] for r in autoclose.audit() if r.get("event") == "retest" and r["task"] == tid]


def test_measures_again_without_the_agent(auto):
    tid = measure()
    assert retests.tick() == [tid]
    s = db.list_stages(tid)[0]
    assert s["status"] == "running" and stage_result.RETEST_OPTION in s["pending_answer"]
    assert "User" not in s["pending_answer"].split("(")[0]
    (channel, card), = auto.posts
    assert channel == "demo-lead" and card["title"].startswith(f"Tests neu gestartet: #{tid}")
    assert "Versuch 1 von 2" in card["text"] and card["level"] == "info"
    assert retests.tick() == [] and tries(tid) == [1]      # it runs now


def test_the_same_limit_twice_runs_the_stage_again(auto):
    tid = limit()
    assert retests.tick() == [tid] and db.get_task(tid)["status"] == "running"


def test_recognises_what_the_gates_really_write(auto, monkeypatch):
    """Through complete_stage, not with a stop reason made up here."""
    from test_pipeline_backend import _suite_repos, make_pipeline, stage_text
    monkeypatch.setattr(db, "DEFAULT_AUTOPILOT", "off")    # stages are started by hand here
    hung = _suite_repos(demo_app={"kind": "timeout", "first_kind": "timeout"})
    t = make_pipeline(db, ["implementation-engineer", "implementation-engineer", "reviewer"], max_rounds=5)[0]["id"]
    for seq in (1, 2):
        sql("UPDATE tasks SET status='plan_ready' WHERE id=?", t)
        db.request_next_stage(t)
        r = db.complete_stage(t, seq, 1, stage_text("pass", "done"), hung)
    assert r["status"] == "blocked"
    sql("UPDATE tasks SET updated_at=? WHERE id=?", iso(1), t)
    assert retests.cut_off(db.get_task(t), db.list_stages(t))["kind"] == "limit"

    t = make_pipeline(db, ["implementation-engineer", "reviewer"])[0]["id"]
    db.request_next_stage(t)
    db.complete_stage(t, 1, 1, stage_text("pass", "done"), _suite_repos(demo_app={"kind": "infra"}))
    assert retests.cut_off(db.get_task(t), db.list_stages(t))["kind"] == "measure"


def test_repeats_the_users_tap(auto):
    tid = apply()
    assert retests.tick() == [tid] and trigger(tid).exists()
    assert retests.tick() == []           # still on its way


def test_the_tap_is_recorded_by_the_route(auto):
    tid = apply(tapped=False)
    assert retests.tick() == []
    assert auto.client.post(f"/p/demo/api/tasks/{tid}/apply").status_code == 403
    assert auto.user("POST", f"/p/demo/api/tasks/{tid}/apply").status_code == 200
    assert [r["task"] for r in autoclose.audit() if r["event"] == "apply_tap"] == [tid]


def wt(t, **over):
    state(t, **{"pending": True, "applied": None, "applied_at": None, **over})


NOT = {
    "archived": lambda t: chatlog.set_archived(chan(t), True),
    "switched off": lambda t: autoclose.set_on(False),
    "paused": lambda t: sql("UPDATE tasks SET user_paused_at='x' WHERE id=?", t),
}
NOT_STAGE = {
    **NOT,
    "user wrote": lambda t: say(t, (0.8, "user", {"text": "Nicht noch einmal"})),
    "agent works in the chat": lambda t: say(t, (0.8, "busy", {"busy": True})),
    "user took it over": lambda t: autoclose.record("apply_tap", task=t),
    "tap waiting": lambda t: triggers.request(trigger(t)),
    "merged since": lambda t: wt(t, applied_at=iso(0.5)),
}
NOT_MEASURE = {
    **NOT_STAGE,
    "another question": lambda t: stage(t, 1, options_json=json.dumps(["Ja", "Nein"])),
    "more than the one option": lambda t: stage(t, 1, options_json=json.dumps([stage_result.RETEST_OPTION, "x"])),
    "release stage": lambda t: stage(t, 1, role="integration-ops"),
    "too fresh": lambda t: stage(t, 1, updated_at=iso(0.4)),
    "given up": lambda t: stage(t, 1, updated_at=iso(13)),
}
NOT_LIMIT = {
    **NOT_STAGE,
    "red tests too": lambda t: sql("UPDATE tasks SET stop_reason=? WHERE id=?",
                                   f"x {db.STUCK_REASON}TESTS-ZEITLIMIT-app, TESTS-lib", t),
    "red in the last run": lambda t: stage(t, 1, findings_json=json.dumps(
        [{"id": "TESTS-lib", "severity": "high", "text": "x", "resolved": False}])),
    "stopped by the user": lambda t: sql("UPDATE tasks SET stop_reason='stopped by user' WHERE id=?", t),
    "release stage": lambda t: stage(t, 1, role="integration-ops"),
}
NOT_APPLY = {
    **NOT,
    "red tests": lambda t: state(t, pending=True, apply_failed=None),
    "merged since": lambda t: state(t, pending=False, apply_failed={"at": iso(1), "kind": "unmeasured"}),
    "user wrote": lambda t: say(t, (1.2, "user", {"text": "Warte"})),
    "agent worked": lambda t: say(t, (1.2, "busy", {"busy": True}), (1.1, "busy", {"busy": False})),
    "task went on": lambda t: sql("UPDATE tasks SET updated_at=? WHERE id=?", iso(1.2), t),
    "newer tap": lambda t: autoclose.record("apply_tap", task=t),
}


@pytest.mark.parametrize("make, change", [
    *(pytest.param(measure, f, id=f"measure-{k}") for k, f in NOT_MEASURE.items()),
    *(pytest.param(limit, f, id=f"limit-{k}") for k, f in NOT_LIMIT.items()),
    *(pytest.param(apply, f, id=f"apply-{k}") for k, f in NOT_APPLY.items())])
def test_left_to_the_user(auto, make, change):
    tid = make()
    change(tid)
    before = db.get_task(tid)["status"]
    had = trigger(tid).exists()
    assert retests.tick() == [] and auto.posts == [] and trigger(tid).exists() == had
    assert db.get_task(tid)["status"] == before


def test_two_tries_then_the_user(auto):
    tid = measure()
    card = lambda: [r["id"] for r in auto.client.get("/p/demo/api/tasks/closeout").json()]  # noqa: E731
    assert card() == []                    # the autopilot is on it
    for n, hours in ((1, 1.0), (2, 2.1)):
        assert retests.tick() == [tid], n
        sql("UPDATE tasks SET status='awaiting_input' WHERE id=?", tid)
        stage(tid, 1, status="awaiting_input", updated_at=iso(1.0))
        assert retests.tick() == []        # the second one waits two hours
        stage(tid, 1, updated_at=iso(2.1))
    assert tries(tid) == [1, 2] and retests.tick() == [] and card() == [tid]


def test_card_comes_at_once_when_switched_off_and_after_giving_up(auto):
    tid = measure()
    rows = lambda: [r["id"] for r in auto.client.get("/p/demo/api/tasks/closeout").json()]  # noqa: E731
    autoclose.set_on(False)
    assert rows() == [tid]
    autoclose.set_on(True)
    stage(tid, 1, updated_at=iso(13))
    assert rows() == [tid]


def test_waits_for_room_and_starts_one_at_a_time(auto):
    a, b = measure(), limit()
    auto.room = False
    assert retests.tick() == [] and auto.posts == []
    auto.room = True
    assert sorted(retests.tick() + retests.tick()) == [a, b]


def test_an_agent_stage_respects_the_budget(auto, monkeypatch):
    limit()
    monkeypatch.setattr(db, "budget_gate", lambda: (False, "Wochenlimit"))
    assert retests.tick() == []


def test_nothing_runs_without_its_record(auto):
    tid = measure()
    auto.chat_up = False
    assert retests.tick() == [] and tries(tid) == [] and db.get_task(tid)["status"] == "awaiting_input"


def test_task_moved_on_meanwhile(auto, monkeypatch):
    tid = measure()
    monkeypatch.setattr(db, "answer_stage", lambda *a, **k: None)
    assert retests.tick() == [] and auto.posts[-1][1]["title"] == f"Doch nicht neu gestartet: #{tid}"


@pytest.mark.parametrize("change", [
    lambda t: autoclose.set_on(False), lambda t: say(t, (0, "user", {"text": "Halt"})),
    lambda t: chatlog.set_archived(chan(t), True), lambda t: autoclose.record("apply_tap", task=t)])
@pytest.mark.parametrize("make", [measure, limit, apply])
def test_a_change_while_the_record_is_posted_stops_it(auto, monkeypatch, make, change):
    tid = make()
    posts = []
    monkeypatch.setattr(mirror, "_post", lambda ch, path, body: posts.append(body["title"]) or (
        len(posts) == 1 and change(tid)) or True)
    before = db.get_task(tid)["status"]
    assert retests.tick() == [] and not trigger(tid).exists() and db.get_task(tid)["status"] == before
    assert posts[-1].startswith("Doch nicht")


def test_the_automatic_explanation_is_no_word_of_the_user(auto):
    tid = limit()
    say(tid, (0.9, "busy", {"busy": True}), (0.8, "busy", {"busy": False}))
    assert retests.tick() == [tid]


def test_cut_off_apply_comes_back_to_the_lead(auto):
    """Carded before the tap; hidden while the autopilot is on it; then new to the lead."""
    tid = apply()
    rows = lambda: auto.client.get("/p/demo/api/tasks/closeout").json()  # noqa: E731
    failed = {"at": iso(1), "kind": "unmeasured"}
    wt(tid)
    carded = rows()[0]["key"]
    wt(tid, apply_failed=failed)
    assert rows() == [] and retests.tick() == [tid] and rows() == []
    trigger(tid).unlink()
    wt(tid, apply_failed=None)                 # the worker is at it
    assert rows() == []
    wt(tid, apply_failed=failed)
    autoclose.record("retest", task=tid, spot=retests.cut_off(db.get_task(tid), [])["spot"], kind="apply", n=2)
    row, = rows()
    assert row["key"] != carded


def test_an_error_in_the_check_shows_the_card(auto, monkeypatch):
    tid = measure()
    monkeypatch.setattr(autoclose, "audit", lambda: 1 / 0)
    assert [r["id"] for r in auto.client.get("/p/demo/api/tasks/closeout").json()] == [tid]


def test_the_loop_of_the_web_app_runs_it(auto, monkeypatch):
    import asyncio

    import agent_team.app as mod
    tid, naps = measure(), []

    async def nap(s):
        naps.append(s)
        if len(naps) > 1:
            raise asyncio.CancelledError
    monkeypatch.setattr(mod.asyncio, "sleep", nap)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(mod.retest_loop())
    assert tries(tid) == [1]
    monkeypatch.undo()


def test_room(tmp_path, monkeypatch):
    monkeypatch.setattr(retests.os, "cpu_count", lambda: 4)
    mem = tmp_path / "meminfo"

    def has(load, free):
        monkeypatch.setattr(retests.os, "getloadavg", lambda: (0, load, 0))
        mem.write_text(f"MemTotal: 1000 kB\nMemAvailable: {free} kB\nHugePages_Total: 0\n")
        return retests.room(mem)
    assert has(5, 200) and not has(5.1, 200) and not has(1, 100)
    assert retests.room(tmp_path / "none") is False
