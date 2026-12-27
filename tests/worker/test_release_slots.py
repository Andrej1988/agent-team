"""Releases (confirm-role stages) only side by side in disjoint repos, and stage slots
are claimed before the stage coroutine runs."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("claude_agent_sdk")  # chat/worker image only
from agent_team.worker import pipeline, worker  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_slots():
    for s in (worker._execute_slots, worker._release_slots, worker._release_wait_noted,
              worker._in_flight_stage_tasks, worker._in_flight_advise, worker._in_flight_roles):
        s.clear()
    yield
    for s in (worker._execute_slots, worker._release_slots, worker._release_wait_noted,
              worker._in_flight_stage_tasks, worker._in_flight_advise, worker._in_flight_roles):
        s.clear()


def _stage(seq, role, kind=pipeline.KIND_IMPLEMENT):
    return {"seq": seq, "role": role, "kind": kind}


def test_releases_in_disjoint_repos_run_side_by_side_shared_ones_wait():
    assert "integration-ops" in worker.CONFIRM_ROLES
    a = {"id": 1, "repos": ["shop-app", "shop-lib"]}
    claimed = worker._claim_stage_slot(a, _stage(3, "integration-ops"))
    assert worker._release_blocker(2, frozenset({"shop-data"})) is None       # disjoint: may start
    assert worker._release_blocker(2, frozenset({"shop-lib", "x"})) == 1     # shared repo: waits
    assert worker._release_blocker(2, None) == 1                             # no repos named: waits
    assert worker._release_blocker(1, frozenset({"shop-app"})) is None       # never blocks itself
    worker._release_stage_slot(a, _stage(3, "integration-ops"), *claimed)
    assert worker._release_blocker(2, frozenset({"shop-lib"})) is None and not worker._execute_slots


def test_a_release_without_repos_holds_every_other_release():
    a = {"id": 1, "repos": []}
    worker._claim_stage_slot(a, _stage(3, "integration-ops"))
    assert worker._release_blocker(2, frozenset({"shop-data"})) == 1
    assert worker._release_repos({"repos": [".", ""]}) is None


def test_slots_are_taken_before_the_stage_coroutine_runs():
    a = {"id": 1, "repos": ["shop-app"]}
    worker._claim_stage_slot(a, _stage(2, "developer"))
    assert not worker._can_acquire_execute({"id": 2, "repos": ["shop-app"]})


def test_waiting_release_is_noted_once(monkeypatch):
    posted = []

    async def fake_append(tid, kind, event):
        posted.append((tid, kind, event["text"]))

    monkeypatch.setattr(worker, "_safe_append", fake_append)
    b, st = {"id": 2}, _stage(4, "live-release")

    async def go():
        await worker._note_release_wait(b, st, 1)
        await worker._note_release_wait(b, st, 1)

    asyncio.run(go())
    assert len(posted) == 1 and posted[0][:2] == (2, "stage_4") and "#1" in posted[0][2]


def test_waiting_releases_come_before_fresh_stages():
    def cand(tid, prio, at, role):
        return ({"id": tid, "prio": prio, "updated_at": at}, [], _stage(1, role))

    order = sorted([cand(1, 1, "2026-01-01T10:00", "developer"), cand(2, 2, "2026-01-01T11:00", "integration-ops"),
                    cand(3, 1, "2026-01-01T09:00", "developer"), cand(4, 3, "2026-01-01T08:00", "integration-ops")],
                   key=worker._stage_order)
    assert [c[0]["id"] for c in order] == [2, 4, 3, 1]
