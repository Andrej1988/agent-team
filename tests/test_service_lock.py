"""Locked services: only the user's tap on the app's own answer opens them, for
one release stage, and the file for the proxy says no more than that."""

from __future__ import annotations

import dataclasses
import json
import time

import pytest

from agent_team import projects
from agent_team.tasks import answers, db, mirror, service_lock, stage_result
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
    tid, seq, s = asks()
    assert s["options"] == ["Freigeben: demo-live-a, demo-live-b", service_lock.NO] and s["unlock"] == BOTS and s["explained"]
    card = mirror.question_text(db.get_task(tid), s)
    assert "Öffnet die Sperre (Bots mit echtem Geld)" in card and "demo-live-b" in card
    assert service_lock.tick() == [] and file() is None                      # asked, not opened
    tap(user, tid, s)
    f = file()                                                                # there before the stage goes on
    assert f["open"] == [{"task": tid, "stage": seq, "containers": BOTS}] and 0 < f["until"] - time.time() <= service_lock.HOLD_S
    _finish_running(tid)
    assert service_lock.tick() == [] and file() is None


def test_no_other_answer_sounds_like_a_yes(locked):
    """#590: the stage offered "Ja, jetzt freigeben" beside the button that
    opens the lock; the user took that one, twice, and nothing was open."""
    said = ["Ja, jetzt freigeben", "Erst morgen vor Börsenbeginn"]
    s = asks(options=said, option_details=["Ich baue sie neu.", "Ich warte."])[2]
    assert s["options"] == ["Freigeben: demo-live-a, demo-live-b", service_lock.NO] and len(s["option_details"]) == 2
    assert "eigene Antwort" in s["option_details"][1]        # "later" can still be said
    # Nor do its steps for the user, or the note that a tap opens nothing, land on the app's answers.
    s = asks(options=said, option_steps=["make unlock", ""])[2]
    assert s["option_steps"] == [] and not any(answers.NOTHING_OPENS in d for d in s["option_details"])
    # Without the lock the stage's own answers stay as they are.
    assert asks([], options=said, option_details=["a", "b"])[2]["options"] == said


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


def _asked(tid, seq, along, **more):
    out = _result("needs_input", questions=["Darf ich?"], background="Neuer Code.", unlock=BOTS, **more)
    db.complete_stage(tid, seq, db.get_stage(tid, seq)["attempt"], out, {"along": along} if along is not None else {})
    return db.get_stage(tid, seq)


def test_the_card_names_everything_that_comes_along(locked):
    tid, seq = _before_release()
    other = db.create_task("Kauf bei leerem Orderbuch", "", 2, [])["id"]
    db.request_next_stage(tid)
    commits = [{"repo": "demo-bots", "id": str(i), "subject": s} for i, s in enumerate(
        [f"Task #{other} Stufe 1 · Implementation Engineer", f"Task #{tid} Stufe 1 · X", f"Task #{other} Stufe 2 · Y", "Kleineres Image", "Task #999 weg"])]
    s = _asked(tid, seq, {"commits": commits, "since": "2026-12-29T20:46:58+00:00", "unknown": []})
    card = mirror.question_text(db.get_task(tid), s)
    assert card.index("Neuer Code.") < card.index("Was mitkommt") < card.index("Darf ich?") and s["explained"]
    rows = card.split("nicht nur diesen Task:\n")[1].split("\n\n")[0].splitlines()
    assert rows == [f"- #{tid} {db.get_task(tid)['title']} (dieser Task)", "- #999 ", f"- #{other} Kauf bei leerem Orderbuch",
                    "- ohne Task: Kleineres Image (demo-bots)"]


@pytest.mark.parametrize("along,text", [
    (None, "ließ sich nicht feststellen"), ({}, "ließ sich nicht feststellen"), ({"commits": "x"}, "ließ sich nicht feststellen"),
    ({"commits": [], "since": "2026-12-29T20:46:58+00:00", "unknown": []}, "hat sich am Code dieser Dienste nichts geändert"),
    ({"commits": [], "since": "", "unknown": ["demo-live-b"]}, "ließ sich nicht feststellen für: demo-live-b")])
def test_the_card_also_says_what_is_unknown(locked, along, text):
    tid, seq = _before_release()
    db.request_next_stage(tid)
    assert text in _asked(tid, seq, along)["background"]


def test_a_long_background_does_not_push_the_list_out(locked):
    tid, seq = _before_release()
    db.request_next_stage(tid)
    out = _result("needs_input", questions=["?"], background="x " * 4000, unlock=BOTS)
    db.complete_stage(tid, seq, 1, out, {"along": {"commits": [{"repo": "r", "id": str(i), "subject": f"Commit {i}"} for i in range(60)],
                                                   "since": "2026-12-29T20:46:58+00:00", "unknown": []}})
    card = mirror.question_text(db.get_task(tid), db.get_stage(tid, seq))
    assert "Commit 19 (r)" in card and "und 40 weitere" in card and "Mögliche Antworten" in card


def test_a_card_that_is_full_says_what_it_leaves_out(locked):
    tid, seq = _before_release()
    ids = [db.create_task(f"{i} Die Bots" + " sollen bei leerem Orderbuch warten und warnen." * 2, "", 2, [])["id"] for i in range(26)]
    db.request_next_stage(tid)
    s = _asked(tid, seq, {"commits": [{"repo": "r", "id": str(t), "subject": f"Task #{t} Stufe 1"} for t in ids],
                          "since": "2026-12-29T20:46:58+00:00", "unknown": ["demo-live-b"]})
    rows = [x for x in s["background"].splitlines() if x.startswith("- #")]
    assert 10 < len(rows) < 26 and all(x.endswith("warnen.") for x in rows) and s["background"].endswith(f"- … und {26 - len(rows)} weitere")
    assert "nicht feststellen für: demo-live-b" in s["background"]


def test_asked_once_more_it_is_closed_until_the_new_answer(locked):
    user, _ = locked
    tid, seq, s = asks()
    tap(user, tid, s)
    assert service_lock.tick() == BOTS
    s = _asked(tid, seq, None)                                                # something came in since
    assert service_lock.tick() == []
    tap(user, tid, s, index=1)                                                # "Nein" now
    assert db.get_stage(tid, seq)["status"] == "running" and service_lock.tick() == []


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
