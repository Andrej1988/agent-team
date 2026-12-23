"""The headless scout run: a command that hits its Bash timeout must stop,
not move to the background — ``claude -p`` waits for a moved command and then
takes one more turn, whose "the command was stopped" text replaced the report."""

from __future__ import annotations

import asyncio

from agent_team.worker import scouts


def test_scout_cli_runs_without_background_tasks(monkeypatch, tmp_path):
    seen = {}

    class Proc:
        returncode = 0

        async def communicate(self, data):
            return b'{"type":"result","result":"ok"}\n', b""

    async def fake_exec(*cmd, **kw):
        seen.update(kw)
        return Proc()

    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setattr(scouts.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(scouts.usage, "forward", lambda *a, **k: None)
    monkeypatch.setattr(scouts.guard, "cli_settings", lambda: None)
    text, _ = asyncio.run(scouts._run_agent("p", None, str(tmp_path)))
    assert text == "ok"
    assert seen["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert seen["env"]["PATH"] == "/usr/bin"
