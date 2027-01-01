"""Headless worker runs: no background jobs, and one nudge when a stage ends
its turn without the result block ("ich melde mich" after a background job).

Needs the worker image deps (claude_agent_sdk, tasks_api); skipped elsewhere.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("claude_agent_sdk")  # chat/worker image only
import claude_agent_sdk as sdk  # noqa: E402
from agent_team.worker import pipeline, worker  # noqa: E402


def _bash_hook():
    matcher = next(m for m in worker.headless_hooks()["PreToolUse"] if m.matcher == "Bash")
    return matcher.hooks[0]


def test_background_bash_is_refused_foreground_allowed():
    hook = _bash_hook()
    out = asyncio.run(hook({"tool_name": "Bash", "tool_input": {"command": "sleep 900", "run_in_background": True}},
                           None, None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "foreground" in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert asyncio.run(hook({"tool_name": "Bash", "tool_input": {"command": "ls"}}, None, None)) == {}


def test_monitor_and_wakeups_are_not_offered():
    assert {"Monitor", "ScheduleWakeup"} <= set(pipeline.HEADLESS_DISALLOWED_TOOLS)


class _Client:
    """Fake SDK client: one scripted answer per query."""

    def __init__(self, answers):
        self.answers, self.queries = list(answers), []   # None = empty turn (0 turns)

    async def connect(self):
        return None

    async def disconnect(self):
        return None

    async def query(self, text):
        self.queries.append(text)

    async def receive_response(self):
        text = self.answers.pop(0)
        if text is not None:
            yield sdk.AssistantMessage(content=[sdk.TextBlock(text=text)], model="m")
        yield sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                                num_turns=0 if text is None else 1, session_id="s")


def _run(monkeypatch, answers, client=None, complete_fn=None, **more):
    client = client or _Client(answers)
    monkeypatch.setattr(worker, "ClaudeSDKClient", lambda options: client)

    async def _noop(*_a, **_k):
        return None
    monkeypatch.setattr(worker, "_safe_append", _noop)
    monkeypatch.setattr(worker.budget, "record_cost", lambda *a, **k: None)
    done, failed = [], []
    asyncio.run(worker._run_agent_session(
        {"id": 1, "title": "t"}, kind="stage_2", prompt="p", options=worker.ClaudeAgentOptions(),
        extract=lambda full: pipeline.extract_last_section(full, pipeline.STAGE_RESULT_MARKER),
        require_marker=pipeline.STAGE_RESULT_MARKER,
        complete_fn=complete_fn or (lambda tid, text: done.append(text)), fail_fn=lambda *a: failed.append(a),
        no_output_msg="none", complete_label="complete", complete_field="result_chars", backend="claude", **more))
    return client, done, failed


RESULT = '# Stage result\n```json\n{"verdict": "pass", "summary": "fertig"}\n```'


def test_stage_that_promised_to_report_back_is_nudged_once(monkeypatch):
    client, done, failed = _run(monkeypatch, ["Die Messung läuft noch, ich melde mich.", RESULT])
    assert len(client.queries) == 2 and "Automatic message from the worker" in client.queries[1]
    assert done and '"verdict": "pass"' in done[0] and not failed


def test_no_nudge_when_the_result_is_there_and_only_one_nudge(monkeypatch):
    client, _, _ = _run(monkeypatch, [RESULT])
    assert len(client.queries) == 1
    client, _, _ = _run(monkeypatch, ["ich melde mich", "immer noch nicht"])
    assert len(client.queries) == 2   # then the stage goes to the user as before


def test_a_result_can_be_asked_about_once(monkeypatch):
    seen = []

    def ask(text):
        def fn(section):
            seen.append(section)
            return text
        return fn
    other = RESULT.replace("fertig", "jetzt alle")
    client, done, _ = _run(monkeypatch, [RESULT, other], ask_again=ask("was ist mit web?"))
    assert client.queries[1:] == ["was ist mit web?"] and "jetzt alle" in done[0] and '"fertig"' in seen[0]
    assert "jetzt alle" in seen[1] and len(seen) == 2       # the new result is looked at, the same is not asked twice
    client, done, _ = _run(monkeypatch, [RESULT], ask_again=ask(None))
    assert len(client.queries) == 1 and "fertig" in done[0]
    # An answer without a new block: the first result stands.
    client, done, _ = _run(monkeypatch, [RESULT, "web nutzt das nicht"], ask_again=ask("was ist mit web?"))
    assert len(client.queries) == 2 and "fertig" in done[0]


def test_a_second_question_about_the_new_result(monkeypatch):
    asks = iter(["erste?", "zweite?", None])
    client, done, _ = _run(monkeypatch, [RESULT, RESULT.replace("fertig", "zwei"), RESULT.replace("fertig", "drei")],
                           ask_again=lambda section: next(asks))
    assert client.queries[1:] == ["erste?", "zweite?"] and len(done) == 1 and "drei" in done[0]


@pytest.mark.parametrize("how", ["raise", "result", "limit"])
def test_a_finished_result_survives_the_question_about_it(monkeypatch, how):
    """The first answer was complete: a second turn that breaks must not turn a good release into a crashed one."""
    class Breaks(_Client):
        async def receive_response(self):
            if len(self.queries) == 1:
                async for m in super().receive_response():
                    yield m
                return
            if how == "raise":
                raise RuntimeError("API Error: 529 overloaded")
            if how == "limit":
                raise RuntimeError("Claude usage limit reached")
            yield sdk.AssistantMessage(content=[sdk.TextBlock(text="# Stage result\nhalb")], model="m")
            yield sdk.ResultMessage(subtype="error_during_execution", duration_ms=1, duration_api_ms=1, is_error=True, num_turns=1, session_id="s")
    limits = []
    monkeypatch.setattr(worker.tasks_api, "mark_limit_reached", lambda *a: limits.append(a))
    client, done, failed = _run(monkeypatch, [], Breaks([RESULT]), ask_again=lambda section: "was ist mit web?")
    assert len(client.queries) == 2 and len(done) == 1 and '"fertig"' in done[0] and "halb" not in done[0] and not failed and not limits


def test_empty_resumed_turn_resends_the_same_message_once(monkeypatch):
    # A resumed session that answers with zero turns dropped the user's answer:
    # the same message goes again, not the generic nudge.
    client, done, failed = _run(monkeypatch, [None, RESULT])
    assert client.queries == ["p", "p"]
    assert done and not failed
    # Only once; a second empty turn falls through to the nudge.
    client, done, _ = _run(monkeypatch, [None, None, RESULT])
    assert client.queries[:2] == ["p", "p"] and "Automatic message from the worker" in client.queries[2]
    assert done


class _Broken(_Client):
    """Breaks after ``said`` answers: as an exception or as an error result."""

    def __init__(self, said, how):
        super().__init__([])
        self.said, self.how = said, how

    async def receive_response(self):
        for text in self.said:
            yield sdk.AssistantMessage(content=[sdk.TextBlock(text=text)], model="m")
        if self.how == "raise":
            raise RuntimeError("No conversation found with session ID")
        yield sdk.ResultMessage(subtype="error_during_execution", duration_ms=1, duration_api_ms=1, is_error=True,
                                num_turns=0, session_id="s")


@pytest.mark.parametrize("how", ["raise", "result"])
def test_a_dead_session_is_told_apart_from_a_failed_run(monkeypatch, how):
    with pytest.raises(worker.DeadResume):
        _run(monkeypatch, [], _Broken([], how), raise_dead_resume=True)
    for said, more in ((["schon etwas gesagt"], {"raise_dead_resume": True}), ([], {})):
        _, done, failed = _run(monkeypatch, [], _Broken(said, how), **more)
        assert failed and not done


def test_the_session_is_reported_once_per_run(monkeypatch):
    class Inits(_Client):
        async def receive_response(self):
            yield sdk.SystemMessage(subtype="init", data={"session_id": "s1"})
            async for m in super().receive_response():
                yield m
    seen = []
    _run(monkeypatch, [], Inits(["ich melde mich", RESULT]), on_session=lambda *a: seen.append(a))
    assert seen == [("s1", "claude")]


def test_only_stages_are_told_about_the_verdict_wait(monkeypatch):
    client, _, _ = _run(monkeypatch, ["ich melde mich", RESULT])
    assert "`wait`" not in client.queries[1]             # plan, refine, merge repair
    client, _, _ = _run(monkeypatch, ["ich melde mich", RESULT], on_session=lambda *a: None)
    assert "`wait`" in client.queries[1]
    ask = {"tool_name": "Bash", "tool_input": {"command": "x", "run_in_background": True}}
    for stage in (False, True):
        hook = next(m for m in worker.headless_hooks(stage)["PreToolUse"] if m.matcher == "Bash").hooks[0]
        reason = asyncio.run(hook(ask, None, None))["hookSpecificOutput"]["permissionDecisionReason"]
        assert ("`wait`" in reason) is stage


@pytest.mark.parametrize("error,fails", [(worker.tasks_api.TasksApiError("connection failed"), False), (TimeoutError(), False),
                                         (worker.tasks_api.TasksApiError("400", status=400), True), (KeyError("x"), True)])
def test_a_result_that_found_no_web_app_does_not_fail_the_stage(monkeypatch, error, fails):
    def complete(*_a):
        raise error
    _, _, failed = _run(monkeypatch, [RESULT], complete_fn=complete)
    assert bool(failed) is fails
