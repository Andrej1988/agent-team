"""The agent's stream breaking mid-turn (e.g. a message over the SDK buffer
limit) must end the turn with an error and drop the client — not spin."""

from __future__ import annotations

import asyncio

import pytest

runtime = pytest.importorskip("agent_team.chat.runtime")  # needs claude_agent_sdk (chat image)

from agent_team import projects  # noqa: E402
from agent_team.chat import log as chatlog  # noqa: E402


class DeadClient:
    """receive_messages() raises at once, like the SDK after an oversized line."""

    def __init__(self):
        self.reads = 0
        self.disconnected = False

    async def query(self, prompt):
        pass

    async def receive_messages(self):
        self.reads += 1
        raise RuntimeError("JSON message exceeded maximum buffer size")
        yield  # pragma: no cover — makes this an async generator

    async def disconnect(self):
        self.disconnected = True


def test_broken_stream_ends_turn_and_drops_client(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-chat", project="demo", label="Demo", cwd="/tmp")
    rt = runtime.ChannelRuntime(ch, None)
    dead = DeadClient()

    async def fake_get_client():
        if rt.client is None:
            rt.client = dead
            rt.consumer = asyncio.create_task(rt._consume_stream(dead))
        return rt.client

    monkeypatch.setattr(rt, "get_client", fake_get_client)

    async def run():
        await asyncio.wait_for(rt._turn("hallo"), timeout=5)  # used to hang forever
        await asyncio.sleep(0.05)

    asyncio.run(run())
    events = chatlog.read_events("demo-chat")
    assert any(e["type"] == "error" and "abgerissen" in e["text"] for e in events)
    assert [e["type"] for e in events][-2:] == ["busy", "turn_end"]
    assert rt.client is None and dead.disconnected
    assert dead.reads == 1  # no re-read loop


def test_idle_session_is_closed_but_keeps_its_id(tmp_path, monkeypatch):
    """Dozens of open sessions filled the container (OOM killed running
    turns): an unused one is closed, the session id stays for resuming."""
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-chat", project="demo", label="Demo", cwd="/tmp")
    rt = runtime.ChannelRuntime(ch, None)
    rt._set_session("sess-1")
    client = DeadClient()
    rt.client = client

    async def run():
        assert not await rt.close_if_idle(60)          # just used
        rt.last_active -= 120
        rt.pending["x"] = object()
        assert not await rt.close_if_idle(60)          # waits for the user's answer
        rt.pending.clear()
        async with rt.lock:
            assert not await rt.close_if_idle(60)      # a turn is running
        assert await rt.close_if_idle(60)

    asyncio.run(run())
    assert rt.client is None and client.disconnected
    assert rt.state.session_ids.get("claude") == "sess-1"


def test_turn_broken_by_expired_login_runs_again_after_relogin(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-chat", project="demo", label="Demo", cwd="/tmp")
    rt = runtime.ChannelRuntime(ch, None)
    prompts = []

    async def broken(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            raise RuntimeError("Failed to authenticate: OAuth session expired and could not be refreshed")

    monkeypatch.setattr(rt, "_claude_turn", broken)

    async def run():
        await rt._turn("check the bot")
        assert rt.auth_retry and rt.auth_retry[0] == "check the bot"
        failed_at = rt.auth_retry[1]
        assert not await rt.retry_after_login(failed_at - 5)   # login not renewed yet
        assert not await rt.retry_after_login(None)
        assert await rt.retry_after_login(failed_at + 5)
        await rt.turn_task
        assert not await rt.retry_after_login(failed_at + 10)  # only once

    asyncio.run(run())
    assert prompts == ["check the bot", "check the bot"]
    texts = [e.get("text") or "" for e in chatlog.read_events(ch.id)]
    assert any("wieder angemeldet" in t for t in texts)


# ---- results that are not the answer to the prompt ----------------------------

from claude_agent_sdk import (  # noqa: E402
    AssistantMessage, ResultMessage, TaskNotificationMessage, TextBlock, UserMessage,
)


class ScriptClient:
    """Messages come from a queue the test fills; prompts and their uuids are recorded."""

    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[tuple[str, str]] = []

    async def query(self, prompt):
        if isinstance(prompt, str):
            self.sent.append((prompt, ""))
            return
        async for m in prompt:
            self.sent.append((m["message"]["content"], m.get("uuid", "")))

    async def receive_messages(self):
        while True:
            yield await self.q.get()

    async def disconnect(self):
        pass


def result(uuids=None, origin=None, reason="completed"):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                         session_id="s", origin=origin, terminal_reason=reason,
                         user_message_uuid=(uuids or [None])[-1], user_message_uuids=uuids)


def say(text):
    return AssistantMessage(content=[TextBlock(text)], model="m")


def notice():
    return TaskNotificationMessage(subtype="task_notification", data={}, task_id="b1", status="stopped",
                                   output_file="", summary="previous session ended", uuid="n", session_id="s")


def _rt(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-chat", project="demo", label="Demo", cwd="/tmp")
    rt = runtime.ChannelRuntime(ch, None)
    c = ScriptClient()

    async def fake_get_client():
        if rt.client is None:
            rt.client = c
            rt.consumer = asyncio.create_task(rt._consume_stream(c))
        return rt.client

    monkeypatch.setattr(rt, "get_client", fake_get_client)
    return rt, c


async def _until(cond, timeout=3.0):
    for _ in range(int(timeout / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def test_notification_result_on_resume_does_not_end_the_turn(tmp_path, monkeypatch):
    """The incident: on resume the CLI reports a background task of the
    previous session and closes that with a result of its own; the answer to
    the prompt came afterwards and was dropped."""
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        turn = asyncio.create_task(rt._turn("345 hängt?"))
        await _until(lambda: c.sent)
        mid = c.sent[0][1]
        assert mid
        for m in (notice(), result(origin={"kind": "task-notification"}), say("#345 hängt nicht."),
                  result([mid])):
            await c.q.put(m)
        await asyncio.wait_for(turn, 3)

    asyncio.run(run())
    ev = chatlog.read_events("demo-chat")
    types = [e["type"] for e in ev]
    assert any(e["type"] == "assistant" and "345" in e["text"] for e in ev)
    assert types.index("assistant") < types.index("turn_end")
    assert types.count("turn_end") == 1


def test_result_of_another_prompt_does_not_end_the_turn(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        turn = asyncio.create_task(rt._turn("frage"))
        await _until(lambda: c.sent)
        await c.q.put(result(["someone-else"]))
        await asyncio.sleep(0.05)
        assert not turn.done()
        await c.q.put(say("antwort"))
        await c.q.put(result([c.sent[0][1]]))
        await asyncio.wait_for(turn, 3)

    asyncio.run(run())
    assert any(e["type"] == "assistant" for e in chatlog.read_events("demo-chat"))


def test_steered_prompt_answered_in_a_second_result(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        turn = asyncio.create_task(rt._turn("eins"))
        await _until(lambda: c.sent)
        assert (await rt.submit("zwei"))["steered"]
        first, second = c.sent[0][1], c.sent[1][1]
        await c.q.put(say("zu eins"))
        await c.q.put(result([first]))
        await asyncio.sleep(0.05)
        assert not turn.done()                      # "zwei" not answered yet
        await c.q.put(say("zu zwei"))
        await c.q.put(result([second]))
        await asyncio.wait_for(turn, 3)

    asyncio.run(run())
    texts = [e["text"] for e in chatlog.read_events("demo-chat") if e["type"] == "assistant"]
    assert texts == ["zu eins", "zu zwei"]


def test_interrupted_turn_ends_without_uuids(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        turn = asyncio.create_task(rt._turn("lang"))
        await _until(lambda: c.sent)
        await c.q.put(result([], reason="aborted_streaming"))
        await asyncio.wait_for(turn, 3)

    asyncio.run(run())


def test_old_cli_early_result_waits_for_the_answer(tmp_path, monkeypatch):
    """A CLI without uuids in results: a result before any output waits a
    while for the answer instead of ending the turn."""
    rt, c = _rt(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime, "EARLY_RESULT_WAIT_S", 1.0)

    async def run():
        turn = asyncio.create_task(rt._turn("frage"))
        await _until(lambda: c.sent)
        await c.q.put(result(None))
        await asyncio.sleep(0.1)
        assert not turn.done()
        await c.q.put(say("späte antwort"))
        await c.q.put(result(None))
        await asyncio.wait_for(turn, 3)

    asyncio.run(run())
    assert any(e["type"] == "assistant" for e in chatlog.read_events("demo-chat"))


def test_output_outside_a_turn_is_shown_not_dropped(tmp_path, monkeypatch):
    """The agent's text after its turn ended (or on a wake-up) reaches the
    transcript, with busy around it; a message meanwhile steers it."""
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        await rt.get_client()
        await c.q.put(say("nachgereicht"))
        await _until(lambda: rt.bg_busy)
        assert (await rt.submit("und?"))["steered"]
        await c.q.put(UserMessage(content="x"))
        await c.q.put(result(None))
        await _until(lambda: not rt.bg_busy)

    asyncio.run(run())
    ev = chatlog.read_events("demo-chat")
    types = [e["type"] for e in ev]
    assert any(e["type"] == "assistant" and e["text"] == "nachgereicht" for e in ev)
    assert types[-2:] == ["busy", "turn_end"]
    assert ev[types.index("assistant") - 1]["type"] == "busy"
