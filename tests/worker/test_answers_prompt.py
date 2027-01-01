"""The stage learns what a tap does, before it asks, when its answers read as
if a tap did more, and when the answer comes (tasks/answers.py)."""

from __future__ import annotations

import json

import pytest

from agent_team.tasks import answers, stage_result
from agent_team.worker import pipeline, worker

OPENS = "Der Betreiber des Proxys erlaubt docker exec in demo-web"


def section(**body):
    return "# Stage result\n```json\n" + json.dumps({"verdict": "needs_input", "questions": ["Q?"], **body}) + "\n```"


def _role(kind=pipeline.KIND_IMPLEMENT, rid="implementation-engineer"):
    return pipeline.Role(rid, "Rolle", kind, None, "")


TASK = {"id": 7, "title": "T", "details": "D", "plan": {}, "autopilot": "off"}
STAGE = {"seq": 1, "attempt": 1, "status": "running", "goal": "g", "role": "implementation-engineer"}


def test_every_stage_is_told_what_a_tap_does_and_what_none_can_do():
    for role, confirm in ((_role(), frozenset()), (_role(pipeline.KIND_ADVISE, "reviewer"), frozenset()),
                          (_role(rid="release-manager"), frozenset({"release-manager"}))):
        text = pipeline.build_stage_prompt(TASK, {**STAGE, "role": role.id}, [STAGE], role, confirm)
        assert "`\"option_steps\"`" in text and "opens no access" in text and "`\"by_user\": true`" in text


def test_the_planner_gives_no_stage_what_none_can_do():
    text = pipeline.build_plan_prompt({"id": 1, "title": "x"}, [], [])
    assert pipeline.CLOSED in text and '`"user_steps"`' in text


def test_answers_that_sound_like_more_than_a_tap_go_back_once():
    text = pipeline.ask_about_answers(section(options=["So lassen", OPENS]))
    assert f"2. {OPENS}" in text and "1. So lassen" not in text and "option_steps" in text and pipeline.STAGE_RESULT_MARKER in text


@pytest.mark.parametrize("text", [
    section(options=["A", "B"]), section(options=[OPENS], option_steps=["python3 clean.py"]), section(), "kein Block",
    section(options=[OPENS]).replace("needs_input", "pass")])
def test_everything_else_counts_at_once(text):
    assert pipeline.ask_about_answers(text) is None


def test_the_apps_answers_for_locked_services_are_not_questioned(monkeypatch):
    asks = section(options=[OPENS], unlock=["demo-live-a"])
    monkeypatch.setenv("AT_LOCKED_SERVICES", "demo-live-*")
    assert pipeline.ask_about_answers(asks, release=True) is None
    assert pipeline.ask_about_answers(asks)         # only a release can have them opened: here its own answers stay on the card
    monkeypatch.delenv("AT_LOCKED_SERVICES")        # nothing is locked at all
    assert pipeline.ask_about_answers(asks, release=True)


def test_a_release_is_reminded_of_the_way_that_does_open_something(monkeypatch):
    asks = section(options=["Ja, jetzt freigeben: demo-live-a neu bauen"])
    assert "`unlock`" not in pipeline.ask_about_answers(asks, release=True)
    monkeypatch.setenv("AT_LOCKED_SERVICES", "demo-live-*")
    text = pipeline.ask_about_answers(asks, release=True)
    assert "`unlock`" in text and "demo-live-*" in text and "`unlock`" not in pipeline.ask_about_answers(asks)


def test_steps_that_fit_no_answer_go_back():
    text = pipeline.ask_about_answers(section(options=["Aufräumen", "Lassen"], option_steps=["python3 clean.py"]))
    assert "`option_steps`" in text and "as long as" in text


def test_the_worker_asks_each_question_once(monkeypatch):
    """A release whose answers went back may then pass: what it left on the old code is still asked about."""
    monkeypatch.setattr(worker, "_ask_about_services", lambda tid, s: "Dienste?" if '"pass"' in s else None)
    asks = section(options=[OPENS])
    done = asks.replace("needs_input", "pass")
    look = worker._questions_back(7, release=True)
    assert OPENS in look(asks) and look(asks) is None and look(done) == "Dienste?" and look(done) is None
    look = worker._questions_back(7, release=False)
    assert look(done) is None and OPENS in look(asks)


@pytest.mark.parametrize("fresh", [False, True])
def test_the_answer_says_that_it_opened_nothing(fresh):
    tapped = f"{answers.USER_DECISION} {OPENS}"
    told = lambda text, **st: pipeline.TAPPED in pipeline.build_resume_prompt({**STAGE, **st}, text, fresh=fresh)  # noqa: E731
    assert told(tapped)
    assert not told(tapped, unlocked=["demo-live-a"])                       # this one did open something
    assert not told(answers.tapped("Du räumst auf", "python3 clean.py"))    # it says itself what was done
    assert not told("Ich habe den Ordner freigegeben")                      # the user's own words
    assert not told(f"{stage_result.AGENT_ANSWER_MARK}\n{tapped}")
