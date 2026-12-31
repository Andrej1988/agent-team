"""Locked services: only the user's tap on the app's own answer opens them, for
one release stage, and the file for the proxy says no more than that."""

from __future__ import annotations

import dataclasses
import json
import time

import pytest

from agent_team import projects
from agent_team.tasks import db, mirror, service_lock, stage_result
from agent_team.worker import pipeline
from test_tasks_user_only import _asking, _before_release, _finish_running, _pipeline, _result, _url, api  # noqa: F401

BOTS = ["demo-live-a", "demo-live-b"]


@pytest.fixture()
def locked(api, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path / "data")
    with projects.use(dataclasses.replace(projects.current(), locked="Bots mit echtem Geld")):
        monkeypatch.setattr(projects, "get", lambda pid, p=projects.current(): p)
        yield api


def asks(unlock=BOTS, **more):
    """A release stage the user started asks for ``unlock``."""
    tid, seq = _before_release()
    db.request_next_stage(tid)
    _finish_running(tid, _result("needs_input", questions=["Darf ich?"], background="Neuer Code.", unlock=unlock, **more))
    return tid, seq, db.get_stage(tid, seq)


def tap(user, tid, stage, index=0):
    r = user.post(_url(tid, f"/stages/{stage['seq']}/answer-option"), json={"index": index, "attempt": stage["attempt"]})
    assert r.status_code == 200, r.text


def file():
    try:
        return json.loads(service_lock._path().read_text())
    except FileNotFoundError:
        return None


def test_the_tap_opens_and_the_end_closes(locked):
    user, _ = locked
    tid, seq, s = asks(options=["Heute Abend"], option_details=["Ich frage dann wieder."])
    assert s["options"] == ["Freigeben: demo-live-a, demo-live-b", "Heute Abend"] and s["unlock"] == BOTS and s["explained"]
    card = mirror.question_text(db.get_task(tid), s)
    assert "Nur dieser Knopf öffnet die Sperre (Bots mit echtem Geld)" in card and "demo-live-b" in card
    assert service_lock.tick() == [] and file() is None                      # asked, not opened
    tap(user, tid, s)
    f = file()                                                                # there before the stage goes on
    assert f["open"] == [{"task": tid, "stage": seq, "containers": BOTS}] and 0 < f["until"] - time.time() <= service_lock.HOLD_S
    _finish_running(tid)
    assert service_lock.tick() == [] and file() is None


@pytest.mark.parametrize("how", ["other option", "own text", "agent", "skip", "retry"])
def test_nothing_else_opens(locked, how):
    user, agent = locked
    tid, seq, s = asks()
    assert s["options"][1:] == [service_lock.NO]
    if how == "other option":
        tap(user, tid, s, 1)
    elif how == "own text":
        user.post(_url(tid, f"/stages/{seq}/answer"), json={"text": s["options"][0], "attempt": s["attempt"]})
    elif how == "agent":
        body = {"index": 0, "attempt": s["attempt"]}
        assert agent.post(_url(tid, f"/stages/{seq}/answer-option"), json=body).status_code == 403
        assert agent.post(_url(tid, f"/stages/{seq}/answer"), json={"text": s["options"][0]}).status_code == 403
    elif how == "skip":
        user.post(_url(tid, f"/stages/{seq}/skip"))
    else:       # opened, then stopped and started anew: a new run asks again
        tap(user, tid, s)
        db.stop_pipeline(tid)
        assert service_lock.tick() == []
        assert user.post(_url(tid, f"/stages/{seq}/retry")).status_code == 200
        assert db.get_stage(tid, seq)["status"] == "running"
    assert service_lock.tick() == [] and file() is None


def test_a_second_question_adds_and_a_wait_keeps(locked):
    user, _ = locked
    tid, seq, s = asks(BOTS[:1])
    tap(user, tid, s)
    _finish_running(tid, _result("needs_input", questions=["Und der zweite?"], unlock=BOTS[1:]))
    assert service_lock.tick() == []                                          # nobody works: closed
    tap(user, tid, db.get_stage(tid, seq))
    assert service_lock.tick() == BOTS
    _finish_running(tid, _result("needs_input", questions=["Rot oder blau?"], options=["Rot", "Blau"]))
    s = db.get_stage(tid, seq)
    assert s["unlock"] == [] and s["options"] == ["Rot", "Blau"]
    tap(user, tid, s)                                                         # an ordinary answer: what is open stays so
    assert service_lock.tick() == BOTS


@pytest.mark.parametrize("unlock", ["demo-live-a", ["demo-live-*"], ["demo-live-a", "x/../y"], ["-a"], [""], [1], [f"a{i}" for i in range(20)], {}, None])
def test_only_exact_names(locked, unlock):
    s = asks(unlock)[2]
    assert s["unlock"] == [] and not any("Freigeben" in o for o in s["options"])


def test_only_a_release_stage_and_only_where_something_is_locked(locked):
    tid = _pipeline(["implementation-engineer"])
    assert _asking(tid, unlock=BOTS)["unlock"] == []
    with projects.use(dataclasses.replace(projects.current(), locked="")):
        assert asks()[2]["unlock"] == [] and service_lock.tick() == []


def test_the_file_is_renewed_and_not_for_ever(locked):
    user, _ = locked
    tid, seq, s = asks()
    tap(user, tid, s)
    until, now = file()["until"], time.time()
    service_lock.tick(now + 30)
    assert file()["until"] == until
    service_lock.tick(now + 90)
    assert file()["until"] == pytest.approx(now + 90 + service_lock.HOLD_S)
    assert service_lock.tick(now + service_lock.MAX_S + 60) == [] and file() is None


def test_a_broken_file_is_written_anew(locked):
    user, _ = locked
    tid, _, s = asks()
    tap(user, tid, s)
    same = json.dumps({**file(), "until": "soon"})
    for bad in ("", "[]", "{", '{"until": null}', same):
        service_lock._path().write_text(bad)
        assert service_lock.tick() == BOTS and file()["open"][0]["containers"] == BOTS


def test_an_unlock_beside_another_verdict_is_nothing():
    text = "# Stage result\n```json\n" + json.dumps({"verdict": "pass", "summary": "x", "unlock": BOTS}) + "\n```"
    assert stage_result.parse_stage_result(text).unlock == []


def test_the_release_stage_is_told(monkeypatch):
    role = pipeline.Role("ops", "Ops", "implement", None, "x")
    task, stage = {"id": 1, "title": "t", "details": "", "repos": []}, {"id": 1, "seq": 1, "role": "ops", "kind": "implement", "goal": "g", "status": "running"}
    build = lambda confirm: pipeline.build_stage_prompt(task, stage, [stage], role, frozenset(confirm))  # noqa: E731
    assert "Locked services" not in build(["ops"])
    monkeypatch.setenv("AT_LOCKED_SERVICES", "demo-live-*")
    assert '"unlock": ["<container>", ...]' in build(["ops"]) and "demo-live-*: Docker refuses" in build(["ops"])
    assert "Locked services" not in build(["other"])


def test_the_loop_runs_in_the_app():
    from agent_team import app
    assert "unlock_loop()" in open(app.__file__, encoding="utf-8").read().split("async def lifespan")[1]
