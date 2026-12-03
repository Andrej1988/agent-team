"""Conflicts with the live branch before the final review / the release are
resolved by one agent session in the worktree — no extra stage (#89)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("claude_agent_sdk")  # chat/worker image only
from agent_team.worker import worker, workspace  # noqa: E402

CONFLICT = [{"repo": "demo-monitoring", "path": "/w/demo-monitoring", "base": "main", "files": ["a.py"]}]
STAGES = [{"seq": 1, "role": "implementation-engineer"}, {"seq": 2, "role": "reviewer"}]


@pytest.fixture()
def calls(monkeypatch):
    rec = {"notes": [], "sessions": [], "syncs": 0, "left": []}

    def fake_sync(lay, tid, env=None):
        rec["syncs"] += 1
        return CONFLICT if rec["syncs"] == 1 else rec["left"]

    async def fake_session(task, **kw):
        rec["sessions"].append(kw)
        await asyncio.to_thread(kw["complete_fn"], task["id"], "a.py: both settings kept")
        return "a.py: both settings kept", ""

    monkeypatch.setattr(worker, "WS", SimpleNamespace(ws=lambda tid: Path("/tmp/ws")))
    monkeypatch.setattr(workspace, "sync_live", fake_sync)
    monkeypatch.setattr(workspace, "stage_env", lambda lay, tid, ident: {})
    monkeypatch.setattr(worker, "_run_agent_session", fake_session)
    monkeypatch.setattr(worker, "_notify_task", lambda tid, title, text, buttons=None: rec["notes"].append(title))
    return rec


def run(stages=STAGES):
    return asyncio.run(worker._sync_live({"id": 5, "title": "t"}, stages, "stage_3", {}, "why"))


def test_conflict_resolved_by_the_implementing_role(calls):
    assert run() is None
    assert len(calls["sessions"]) == 1 and calls["syncs"] == 2
    prompt = calls["sessions"][0]["prompt"]
    assert "git merge" in prompt and "live branch `main`" in prompt and "a.py" in prompt and "BOTH sides" in prompt
    assert calls["notes"] == ["⚠️ Konflikt mit dem Live-Branch", "✓ Konflikt mit dem Live-Branch aufgelöst"]


def test_unresolved_conflict_is_an_error(calls):
    calls["left"] = CONFLICT
    err = run()
    assert err and "nicht aufgelöst" in err and "a.py" in err


def test_no_conflict_no_session(calls, monkeypatch):
    monkeypatch.setattr(workspace, "sync_live", lambda lay, tid, env=None: [])
    assert run() is None and calls["sessions"] == [] and calls["notes"] == []


def test_without_an_implementing_role_nothing_is_attempted(calls):
    err = run([{"seq": 1, "role": "quant"}])
    assert err and "keine Umsetzungs-Rolle" in err and calls["sessions"] == []
