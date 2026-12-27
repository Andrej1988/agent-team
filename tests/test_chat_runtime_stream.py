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


# ---- commands the Bash timeout moved to the background -------------------------

from claude_agent_sdk import ToolResultBlock, ToolUseBlock  # noqa: E402

LIMIT = 'Background command "grep -r x ." was stopped after reaching its background time limit'


def moved(tid, prefix=""):
    text = (f"{prefix}Command did not complete within its 120s timeout and was moved to the "
            f"background (ID: {tid}). Output is being written to: /tmp/x.output.")
    return UserMessage(content=[ToolResultBlock(tool_use_id="t", content=text)])


def stopped(tid, status="stopped", summary=LIMIT):
    return TaskNotificationMessage(subtype="task_notification", data={}, task_id=tid, status=status,
                                   output_file="", summary=summary, uuid="n", session_id="s")


async def _answered_turn(rt, c, *before):
    """One user turn: ``before`` messages, the answer "fertig", its result."""
    turn = asyncio.create_task(rt._turn("suche"))
    await _until(lambda: c.sent)
    for m in (*before, say("fertig"), result([c.sent[-1][1]])):
        await c.q.put(m)
    await asyncio.wait_for(turn, 3)


async def _drain(c):
    await _until(lambda: c.q.empty())
    await asyncio.sleep(0.05)


def test_task_notice_inside_a_turn_is_logged(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)
    asyncio.run(_answered_turn(rt, c, notice()))
    ev = chatlog.read_events("demo-chat")
    assert any(e["type"] == "bg" and "bg task b1 stopped" in e["text"] for e in ev)


def test_auto_moved_command_is_recorded(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)
    structured = UserMessage(content=[ToolResultBlock(tool_use_id="t", content="partial output")],
                             tool_use_result={"backgroundTaskId": "b9", "timedOutAfterMs": 120000})
    deliberate = UserMessage(content=[ToolResultBlock(
        tool_use_id="t", content="Command running in background with ID: b2")],
        tool_use_result={"backgroundTaskId": "b2"})
    at_max = UserMessage(content=[ToolResultBlock(
        tool_use_id="t", content="Command was moved to the background (ID: b10) after running for 600s, "
                                 "the maximum for a foreground command.")])
    at_max_meta = UserMessage(content=[ToolResultBlock(tool_use_id="t", content="…")],
                              tool_use_result={"backgroundTaskId": "b11", "backgroundLimitMs": 1800000})
    asyncio.run(_answered_turn(rt, c, moved("b7"), moved("b8", prefix="x" * 5000 + "\n"), structured,
                               deliberate, at_max, at_max_meta))
    assert rt._auto_bg == {"b7", "b8", "b9", "b10", "b11"}


def test_time_limit_stop_of_auto_moved_command_stays_quiet(tmp_path, monkeypatch):
    """The incident: half an hour after the answer the CLI stops a search the
    agent had long given up on, wakes it, and the user gets "my search was
    stopped, nothing changes" as a new answer with a push."""
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        await _answered_turn(rt, c, moved("b7"))
        for m in (stopped("b7"), say("Eine breite Suche wurde abgebrochen."),
                  result(origin={"kind": "task-notification"})):
            await c.q.put(m)
        await _drain(c)

    asyncio.run(run())
    ev = chatlog.read_events("demo-chat")
    assert [e["text"] for e in ev if e["type"] == "assistant"] == ["fertig"]
    assert [e["type"] for e in ev].count("turn_end") == 1
    assert not rt.bg_busy
    assert any(e["type"] == "bg" and "abgebrochen" in e["text"] for e in ev)   # still traceable
    assert "b7" not in rt._auto_bg


def test_time_limit_stop_of_deliberate_task_is_shown(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        await _answered_turn(rt, c)
        for m in (stopped("b2"), say("Der Backtest lief ins Zeitlimit."),
                  result(origin={"kind": "task-notification"})):
            await c.q.put(m)
        await _drain(c)

    asyncio.run(run())
    ev = chatlog.read_events("demo-chat")
    assert [e["text"] for e in ev if e["type"] == "assistant"] == ["fertig", "Der Backtest lief ins Zeitlimit."]
    assert [e["type"] for e in ev].count("turn_end") == 2


def test_auto_moved_command_that_completes_is_shown(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        await _answered_turn(rt, c, moved("b7"))
        for m in (stopped("b7", status="completed", summary="exit code 0"), say("Die Suite ist grün."),
                  result(origin={"kind": "task-notification"})):
            await c.q.put(m)
        await _drain(c)

    asyncio.run(run())
    texts = [e["text"] for e in chatlog.read_events("demo-chat") if e["type"] == "assistant"]
    assert texts == ["fertig", "Die Suite ist grün."]


def test_quiet_wake_that_starts_working_is_shown(tmp_path, monkeypatch):
    """Fail open: an agent that acts on the stop (a tool call) is doing real work."""
    rt, c = _rt(tmp_path, monkeypatch)
    acting = AssistantMessage(content=[ToolUseBlock(id="u1", name="Bash", input={"command": "ls"})], model="m")

    async def run():
        await _answered_turn(rt, c, moved("b7"))
        for m in (stopped("b7"), acting, say("Gefunden."), result(origin={"kind": "task-notification"})):
            await c.q.put(m)
        await _drain(c)

    asyncio.run(run())
    ev = chatlog.read_events("demo-chat")
    assert [e["text"] for e in ev if e["type"] == "assistant"] == ["fertig", "Gefunden."]
    assert any(e["type"] == "tool_use" for e in ev)
    assert [e["type"] for e in ev].count("turn_end") == 2 and not rt.bg_busy


def test_output_after_a_quiet_wake_is_shown_again(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        await _answered_turn(rt, c, moved("b7"))
        for m in (stopped("b7"), say("Suche abgebrochen."), result(origin={"kind": "task-notification"}),
                  say("Etwas anderes."), result(origin={"kind": "task-notification"})):
            await c.q.put(m)
        await _drain(c)

    asyncio.run(run())
    texts = [e["text"] for e in chatlog.read_events("demo-chat") if e["type"] == "assistant"]
    assert texts == ["fertig", "Etwas anderes."]


def test_answer_to_another_task_is_not_muted_by_a_quiet_stop(tmp_path, monkeypatch):
    """A deliberate task finishes, then the abandoned search hits its limit
    before the agent replies: the reply is about the task and must be shown."""
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        await _answered_turn(rt, c, moved("b7"))
        for m in (stopped("b2", status="completed", summary="exit code 0"), stopped("b7"),
                  say("Der Backtest ist fertig."), result(origin={"kind": "task-notification"})):
            await c.q.put(m)
        await _drain(c)

    asyncio.run(run())
    texts = [e["text"] for e in chatlog.read_events("demo-chat") if e["type"] == "assistant"]
    assert texts == ["fertig", "Der Backtest ist fertig."]


def test_turn_cut_off_by_a_restart_is_closed_at_start(tmp_path, monkeypatch):
    """The chat service restarted mid-turn: the log's last busy event stayed
    true and the app showed "arbeitet …" for days. A new process closes it."""
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-chat", project="demo", label="Demo", cwd="/tmp")
    old = runtime.ChannelRuntime(ch, None)
    old.log.append("busy", busy=True)
    old.log.append("tool_use", name="Bash", text="sleep 600")
    rt = runtime.ChannelRuntime(ch, None)
    assert rt.close_interrupted_turn()
    ev = chatlog.read_events("demo-chat")
    assert [e["type"] for e in ev][-3:] == ["system", "busy", "turn_end"] and ev[-2]["busy"] is False
    assert "neu gestartet" in ev[-3]["text"]
    assert not rt.close_interrupted_turn()                  # once only; an idle chat stays untouched
    assert not runtime.ChannelRuntime(projects.Channel(id="other-chat", project="demo", label="O", cwd="/tmp"),
                                      None).close_interrupted_turn()


def started(tid, desc="Workflow"):
    from claude_agent_sdk import TaskStartedMessage
    return TaskStartedMessage(subtype="task_started", data={}, task_id=tid, description=desc, uuid="u", session_id="s")


def finished(tid):
    return TaskNotificationMessage(subtype="task_notification", data={}, task_id=tid, status="completed",
                                   output_file="", summary="done", uuid="n", session_id="s")


def test_background_work_after_the_turn_counts_as_working(tmp_path, monkeypatch):
    """A workflow with sub-agents runs on after the agent ended its turn: the
    chat must not look idle, and the idle reaper must not kill it."""
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        turn = asyncio.create_task(rt._turn("prüf das Rezept"))
        await _until(lambda: c.sent)
        for m in (started("wf1"), say("Ich melde mich, wenn die Prüfer fertig sind."), result([c.sent[0][1]])):
            await c.q.put(m)
        await asyncio.wait_for(turn, 3)
        assert rt.bg_running() == 1 and rt.info()["busy"] and rt.info()["bg_tasks"] == 1
        rt.last_active -= 3600
        assert not await rt.close_if_idle(60)           # would kill the workflow
        await c.q.put(started("sh2", "sleep"))
        await c.q.put(finished("wf1"))
        await _until(lambda: "wf1" not in rt.bg_tasks)
        await rt.drop_client(keep_session=True)         # the CLI's tasks end with it

    asyncio.run(run())
    bg = [e for e in chatlog.read_events("demo-chat") if e["type"] == "bg" and e.get("state")]
    assert [(e["task"], e["state"], e["running"]) for e in bg] == [
        ("wf1", "started", 1), ("sh2", "started", 2), ("wf1", "done", 1), ("sh2", "done", 0)]
    assert not rt.info()["busy"] and rt.bg_running() == 0


def test_restart_closes_background_tasks_of_the_old_process(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-chat", project="demo", label="Demo", cwd="/tmp")
    old = runtime.ChannelRuntime(ch, None)
    old.log.append("bg", text="▶ wf", task="wf1", state="started", running=1)
    assert runtime.ChannelRuntime(ch, None).close_interrupted_turn()
    last = chatlog.read_events("demo-chat")[-1]
    assert last["task"] == "wf1" and last["state"] == "done" and last["running"] == 0


def _idle_with_command(rt, c, tid="b7"):
    """A turn whose Bash command outlived its time limit; the agent answered."""
    async def go():
        turn = asyncio.create_task(rt._turn("los"))
        await _until(lambda: c.sent)
        for m in (started(tid, "classify"), moved(tid), say("Ich melde mich, wenn der Lauf fertig ist."),
                  result([c.sent[0][1]])):
            await c.q.put(m)
        await asyncio.wait_for(turn, 3)
    return go()


def test_a_detached_command_shows_and_keeps_the_session(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        await _idle_with_command(rt, c)
        info = rt.info()
        assert (info["bg_tasks"], info["bg_detached"], info["busy"]) == (0, 1, False)
        rt.last_active -= 3600
        assert not await rt.close_if_idle(60)           # would kill the command
        await c.q.put(finished("b7"))
        await _until(lambda: not rt.bg_tasks)
        await _drain(c)

    asyncio.run(run())
    bg = [e for e in chatlog.read_events("demo-chat") if e["type"] == "bg" and e.get("state")]
    assert [(e["state"], e["running"], e["detached"]) for e in bg] == [
        ("started", 1, 0), ("detached", 0, 1), ("done", 0, 0)]
    assert rt.cut_off_work() == []


def test_the_agent_looks_after_what_a_restart_cut_off_once(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        await _idle_with_command(rt, c)
        await rt.drop_client(keep_session=True, restart=True)

    asyncio.run(run())
    new = runtime.ChannelRuntime(rt.ch, None)
    new.close_interrupted_turn()
    assert new.cut_off_work() == ["classify"]
    prompts = []

    async def turn(prompt):
        prompts.append(prompt)
        new.log.append("busy", busy=True)
        new.log.append("busy", busy=False)
    monkeypatch.setattr(new, "_turn", turn)

    async def follow():
        new.state.session_ids["claude"] = "s1"
        new.state.autopilot["on"] = True
        assert not await new.follow_up_cut_off()        # the autopilot goes on by itself
        new.state.autopilot["on"] = False
        assert await new.follow_up_cut_off()
        await new.turn_task
        assert not await new.follow_up_cut_off()
    asyncio.run(follow())
    assert len(prompts) == 1 and "classify" in prompts[0] and "Do not start the command again" in prompts[0]
    assert not any(e["type"] == "user" and "classify" in (e.get("text") or "")
                   for e in chatlog.read_events("demo-chat"))


def test_a_killed_service_leaves_no_detached_command_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-chat", project="demo", label="Demo", cwd="/tmp")
    old = runtime.ChannelRuntime(ch, None)
    old.log.append("bg", text="▶ bg task b1 started — classify", task="b1", state="started", running=1, detached=0)
    old.log.append("bg", text="· b1", task="b1", state="detached", running=0, detached=1)
    new = runtime.ChannelRuntime(ch, None)
    assert new.close_interrupted_turn() and new.cut_off_work() == ["classify"]
    assert chatlog.read_events("demo-chat")[-1]["detached"] == 0
    # a turn cut off with it: the user is asked to send again, no second voice
    old.log.append("busy", busy=True)
    old.log.append("bg", text="▶ bg task b2 started — x", task="b2", state="started", running=1, detached=0)
    new = runtime.ChannelRuntime(ch, None)
    assert new.close_interrupted_turn() and new.cut_off_work() == []


def test_a_dropped_session_is_no_restart(tmp_path, monkeypatch):
    rt, c = _rt(tmp_path, monkeypatch)

    async def run():
        await _idle_with_command(rt, c)
        await rt.drop_client(keep_session=True)
    asyncio.run(run())
    assert rt.cut_off_work() == []
