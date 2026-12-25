"""The background loops that let parked tasks go on (app.py): one controlled
round each, no sleeping. An error in one project must not hold up another."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import agent_team.app as app_mod
from agent_team import projects
from agent_team.tasks import db


class _Done(BaseException):
    """Ends the endless loop from its sleep()."""


@pytest.fixture()
def rounds(tmp_path, monkeypatch):
    """``run(loop, n)``: n rounds of a loop, with projects p1 (first) and p2;
    returns the seconds it wanted to sleep after each."""
    monkeypatch.setattr(projects, "_registry", {
        pid: projects.Project(id=pid, name=pid, data_dir=tmp_path / pid, team_dir=tmp_path, tasks=tasks)
        for pid, tasks in (("p0", False), ("p1", True), ("p2", True))})

    def run(loop, n=1):
        slept = []

        async def sleep(s):
            slept.append(s)
            if len(slept) >= n:
                raise _Done

        monkeypatch.setattr(app_mod, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep))
        with pytest.raises(_Done):
            asyncio.run(loop())
        return slept
    return run


def _budget(monkeypatch, allowed):
    monkeypatch.setattr(app_mod.budget, "decision", lambda for_tasks=False: SimpleNamespace(allowed=allowed))


def _parked(monkeypatch, tasks, status=None):
    """tasks: project -> ids parked there (or an exception). Records resumes."""
    resumed = []

    def paused():
        got = tasks.get(projects.current().id, [])
        if isinstance(got, Exception):
            raise got
        return [{"id": i, "paused_reason": "Budget"} for i in got]

    def resume(tid):
        resumed.append((projects.current().id, tid))
        return {"id": tid, "status": (status or {}).get(tid, "running")}

    monkeypatch.setattr(db, "budget_paused_tasks", paused)
    monkeypatch.setattr(db, "resume_budget_paused", resume)
    return resumed


# ---- resume_loop: stages the budget parked -----------------------------------

def test_free_budget_starts_one_task_per_project_and_round(rounds, monkeypatch):
    _budget(monkeypatch, True)
    resumed = _parked(monkeypatch, {"p0": [9], "p1": [1, 2], "p2": [3]})
    assert rounds(app_mod.resume_loop) == [300]
    assert resumed == [("p1", 1), ("p2", 3)]          # p0 has no tasks backend


def test_a_task_that_stays_parked_does_not_block_the_next_one(rounds, monkeypatch):
    _budget(monkeypatch, True)
    resumed = _parked(monkeypatch, {"p1": [1, 2, 3]}, status={1: "plan_ready"})
    rounds(app_mod.resume_loop)
    assert resumed == [("p1", 1), ("p1", 2)]


def test_no_budget_starts_nothing(rounds, monkeypatch):
    _budget(monkeypatch, False)
    resumed = _parked(monkeypatch, {"p1": [1]})
    rounds(app_mod.resume_loop, 2)
    assert resumed == []


def test_an_error_in_one_project_does_not_stop_the_other_one(rounds, monkeypatch):
    _budget(monkeypatch, True)
    resumed = _parked(monkeypatch, {"p1": OSError("database is locked"), "p2": [3]})
    rounds(app_mod.resume_loop)
    assert resumed == [("p2", 3)]


def test_the_resume_loop_survives_a_failing_budget_check(rounds, monkeypatch):
    answers = iter([OSError("no samples"), SimpleNamespace(allowed=True)])

    def decision(for_tasks=False):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(app_mod.budget, "decision", decision)
    resumed = _parked(monkeypatch, {"p1": [1]})
    assert rounds(app_mod.resume_loop, 2) == [300, 300]
    assert resumed == [("p1", 1)]


# ---- wake_loop: stages that wait for a time ------------------------------------

def test_due_waits_are_woken_in_every_project(rounds, monkeypatch):
    seen = []

    def wake():
        seen.append(projects.current().id)
        return [1]

    monkeypatch.setattr(db, "wake_waiting", wake)
    assert rounds(app_mod.wake_loop, 2) == [30, 30]
    assert seen == ["p1", "p2"] * 2


def test_an_error_while_waking_one_project_does_not_stop_the_other_one(rounds, monkeypatch):
    seen = []

    def wake():
        seen.append(projects.current().id)
        if seen[-1] == "p1":
            raise OSError("database is locked")
        return []

    monkeypatch.setattr(db, "wake_waiting", wake)
    rounds(app_mod.wake_loop, 2)
    assert seen == ["p1", "p2"] * 2
