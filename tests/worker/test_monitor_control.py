"""worker/monitor_control.py: the requests the Tasks UI leaves in the control
folder (Claude login, CLI upgrade, model catalog) and the answers."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from agent_team.worker import monitor_control as mc

pytestmark = pytest.mark.generic


@pytest.fixture()
def control(tmp_path, monkeypatch):
    """No CLI, no network: commands answer from ``answers``, logins are noted."""
    c = SimpleNamespace(dir=tmp_path / "control", runs=[], logins=[], gate=None, answers={})
    c.dir.mkdir()
    monkeypatch.setattr(mc, "CONTROL_DIR", c.dir)
    monkeypatch.setattr(mc, "_busy", None)
    monkeypatch.setattr(mc, "_auth_busy", None)
    monkeypatch.setattr(mc, "_catalog_at", time.monotonic())         # not due

    async def run(cmd, timeout):
        what = "upgrade" if cmd is mc.UPGRADE_CMD else "catalog"
        c.runs.append(what)
        if c.gate is not None:
            await c.gate.wait()
        return c.answers.get(what, (0, '{"models": []}', ""))

    async def login(folder, request_id):
        c.logins.append(request_id)
        if c.gate is not None:
            await c.gate.wait()

    monkeypatch.setattr(mc, "_run", run)
    monkeypatch.setattr(mc.claude_login, "login", login)
    return c


async def _settle():
    for t in (mc._busy, mc._auth_busy):
        if t is not None:
            await t


def _ask(control, name, payload):
    (control.dir / name).write_text(payload if isinstance(payload, str) else json.dumps(payload))


def test_an_upgrade_is_answered_once_and_refreshes_the_catalog(control):
    control.answers["upgrade"] = (3, "\n".join(f"line {n}" for n in range(20)), "")

    async def go():
        _ask(control, "cli-upgrade.request", {"id": "a1"})
        mc.tick()
        await _settle()
        mc.tick()                       # the request is gone: nothing runs twice
        await _settle()

    asyncio.run(go())
    assert control.runs == ["upgrade", "catalog"]
    res = json.loads((control.dir / "cli-upgrade.result.json").read_text())
    assert (res["id"], res["exit_code"], res["log"]) == ("a1", 3, [f"line {n}" for n in range(10, 20)])


def test_the_upgrade_log_shown_in_the_browser_holds_no_secret(control):
    control.answers["upgrade"] = (1, "", "npm error token=sk-ant-api03-" + "x" * 40)

    async def go():
        _ask(control, "cli-upgrade.request", {"id": "a1"})
        mc.tick()
        await _settle()

    asyncio.run(go())
    text = (control.dir / "cli-upgrade.result.json").read_text()
    assert "npm error" in text and "sk-ant-api03-xxxx" not in text


def test_one_background_job_at_a_time_and_the_login_does_not_wait_for_it(control):
    async def go():
        control.gate = asyncio.Event()
        _ask(control, "catalog.request", {})
        mc.tick()
        await asyncio.sleep(0)
        _ask(control, "cli-upgrade.request", {"id": "b"})
        _ask(control, "claude-login.request", {"id": "l1", "at": time.time()})
        mc.tick()
        await asyncio.sleep(0)
        assert (control.runs, control.logins) == (["catalog"], ["l1"])
        _ask(control, "claude-login.request", {"id": "l2", "at": time.time()})
        mc.tick()
        await asyncio.sleep(0)
        assert control.logins == ["l1"]                              # never two logins at once
        assert (control.dir / "claude-login.request").exists() and (control.dir / "cli-upgrade.request").exists()
        control.gate.set()
        await _settle()
        mc.tick()
        await _settle()

    asyncio.run(go())
    assert control.runs == ["catalog", "upgrade", "catalog"] and control.logins == ["l1", "l2"]


def test_a_login_request_from_before_a_restart_is_dropped(control):
    """The browser that asked is long gone; a login now would only surprise."""
    async def go():
        _ask(control, "claude-login.request", {"id": "old", "at": time.time() - 31})
        mc.tick()
        await _settle()

    asyncio.run(go())
    assert control.logins == [] and not (control.dir / "claude-login.request").exists()


@pytest.mark.parametrize("payload", ["{", "[]", "null", '{"at": null}', '{"id": "x", "at": "soon"}'])
def test_a_broken_request_is_dropped_and_blocks_nothing(control, payload):
    async def go():
        for name in ("claude-login.request", "cli-upgrade.request"):
            _ask(control, name, payload)
        _ask(control, "catalog.request", {})
        for _ in range(2):
            mc.tick()                   # must not raise: the worker's poll loop calls it
            await _settle()

    asyncio.run(go())
    assert control.logins == [] and not list(control.dir.glob("*.request"))
    assert "catalog" in control.runs


@pytest.mark.parametrize("answer", [(1, "", "boom token=sk-ant-api03-" + "x" * 40), (0, "no json", "")])
def test_a_failed_catalog_says_so_without_secrets_and_waits_for_its_turn(control, monkeypatch, answer):
    control.answers["catalog"] = answer
    monkeypatch.setattr(mc, "_catalog_at", time.monotonic() - mc.CATALOG_EVERY_S)

    async def go():
        for _ in range(3):
            mc.tick()
            await _settle()

    asyncio.run(go())
    text = (control.dir / "model-catalog.json").read_text()
    assert json.loads(text)["error"] and "sk-ant-api03-xxxx" not in text
    assert control.runs == ["catalog"]                               # not again on every tick


def test_a_command_that_hangs_is_killed(monkeypatch):
    procs, start = [], asyncio.create_subprocess_exec

    async def spy(*a, **k):
        procs.append(await start(*a, **k))
        return procs[0]
    monkeypatch.setattr(mc.asyncio, "create_subprocess_exec", spy)

    async def go():
        res = await mc._run(["sleep", "60"], timeout=0.1)
        return res, await asyncio.wait_for(procs[0].wait(), 10)

    (code, _, err), exit_code = asyncio.run(go())
    assert code == -1 and "timed out" in err and exit_code == -9
