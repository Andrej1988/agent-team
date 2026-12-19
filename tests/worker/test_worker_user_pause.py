"""Worker: tasks paused by the user start no refine, plan or stage run."""

from __future__ import annotations

import pytest

pytest.importorskip("claude_agent_sdk")  # chat/worker image only
from agent_team.worker import worker  # noqa: E402


def test_worker_skips_user_paused():
    tasks = [
        {"id": 1, "user_paused_at": None},
        {"id": 2, "user_paused_at": "2026-12-19T10:00:00+01:00"},
        {"id": 3},  # backend without the column
        {"id": 4, "user_paused_at": ""},
    ]
    assert [t["id"] for t in worker._not_user_paused(tasks)] == [1, 3, 4]
    assert worker._not_user_paused([]) == []
