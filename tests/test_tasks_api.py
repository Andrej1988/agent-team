"""What the worker reports survives a restart of the web app."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "base"))
import tasks_api  # noqa: E402

AWAY = tasks_api.TasksApiError("connection failed")


def err(status):
    return tasks_api.TasksApiError(str(status), status=status)


@pytest.mark.parametrize("answers,want", [
    ([AWAY, TimeoutError(), "ok"], "ok"),
    ([err(503), "ok"], "ok"),
    ([AWAY, err(409)], None),       # the first try had arrived
    ([err(409)], 409), ([err(404)], 404), ([AWAY, err(400)], 400)])
def test_patient(monkeypatch, answers, want):
    slept, left = [], list(answers)

    def request(*a):
        x = left.pop(0)
        if isinstance(x, Exception):
            raise x
        return x
    monkeypatch.setattr(tasks_api, "_request", request)
    monkeypatch.setattr(tasks_api.time, "sleep", slept.append)
    if isinstance(want, int):
        with pytest.raises(tasks_api.TasksApiError) as e:
            tasks_api.stage_fail(1, 1, 1, "x")
        assert e.value.status == want
    else:
        assert tasks_api.stage_fail(1, 1, 1, "x") == want
    assert not left and len(slept) == len(answers) - 1


def test_gives_up_in_the_end(monkeypatch):
    slept = []
    monkeypatch.setattr(tasks_api, "_request", lambda *a: (_ for _ in ()).throw(AWAY))
    monkeypatch.setattr(tasks_api.time, "sleep", slept.append)
    with pytest.raises(tasks_api.TasksApiError):
        tasks_api.set_stage_session(1, 1, 1, "s", "claude")
    assert tuple(slept) == tasks_api.SHORT_RETRY_S
