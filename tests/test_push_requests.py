"""Notes for the push job: only what is merged and released, each apply once."""

from __future__ import annotations

import dataclasses
import json

import pytest

from agent_team import projects
from agent_team.tasks import push_requests
from test_autoclose import env, finished, iso, sql, state  # noqa: F401


@pytest.fixture()
def on(env):  # noqa: F811
    projects.register(dataclasses.replace(projects.current(), push_released=True))
    with projects.use(projects.get("demo")):
        yield env


def notes():
    return sorted(json.loads(p.read_text())["task"] for p in push_requests.root().glob("*.json"))


def test_a_released_task_is_noted_once(on):
    tid = finished()
    state(tid, applied=["demo-monitoring → main 0123abc"])
    assert push_requests.tick() == [tid] and push_requests.tick() == [] and notes() == [tid]


def test_the_note_names_repo_branch_and_commit(on):
    tid = finished()
    state(tid, applied=["demo-monitoring → main 0123abc", ". → master 89abcdef"])
    push_requests.tick()
    note, = (json.loads(p.read_text()) for p in push_requests.root().glob("*.json"))
    assert note["task"] == tid and note["repos"] == [
        {"repo": "demo-monitoring", "branch": "main", "commit": "0123abc"},
        {"repo": ".", "branch": "master", "commit": "89abcdef"}]


def test_done_by_the_job_is_not_noted_again_but_a_new_apply_is(on):
    tid = finished()
    state(tid, applied=["demo-monitoring → main 0123abc"])
    push_requests.tick()
    done = push_requests.root() / "done"
    done.mkdir()
    for p in push_requests.root().glob("*.json"):
        p.rename(done / p.name)
    assert push_requests.tick() == []
    state(tid, applied=["demo-monitoring → main 4567def"], applied_at=iso(4))
    assert push_requests.tick() == [tid]


@pytest.mark.parametrize("case", ["off", "not merged", "not released", "old", "pull request", "not done"])
def test_what_is_not_noted(on, case):
    tid = finished()
    state(tid, applied=["demo-monitoring → main 0123abc"])
    if case == "off":
        projects.register(dataclasses.replace(projects.current(), push_released=False))
    if case == "not merged":
        state(tid, applied=["demo-monitoring → main 0123abc"], pending=True)
    if case == "not released":
        sql("UPDATE task_stages SET verdict='fail' WHERE task_id=? AND seq=3", tid)
    if case == "old":
        state(tid, applied=["demo-monitoring → main 0123abc"], applied_at=iso(100))
    if case == "pull request":
        state(tid, applied=["demo-monitoring: https://example.invalid/pull/1"])
    if case == "not done":
        sql("UPDATE tasks SET status='plan_ready' WHERE id=?", tid)
    with projects.use(projects.get("demo")):
        assert push_requests.tick() == [] and notes() == []


def test_the_setting():
    assert projects._flag("shop", {"push_released": True}, "push_released") is True
    assert projects._flag("shop", {}, "push_released") is False
    with pytest.raises(ValueError):
        projects._flag("shop", {"push_released": "ja"}, "push_released")
