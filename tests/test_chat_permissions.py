"""Approvals and questions of a chat, from the agent's request to the answer:
the callback waits, the user answers on the card, the agent gets the decision.
Whatever goes wrong (no answer, stop, reset, restart) ends in a refusal."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

runtime = pytest.importorskip("agent_team.chat.runtime")  # needs claude_agent_sdk (chat image)

from claude_agent_sdk import (  # noqa: E402
    AssistantMessage, PermissionResultAllow, PermissionResultDeny, ResultMessage, TextBlock, ToolPermissionContext)
from claude_agent_sdk.types import PermissionRuleValue, PermissionUpdate  # noqa: E402

from agent_team import log_redaction, projects  # noqa: E402
from agent_team.chat import log as chatlog  # noqa: E402

CH = "demo-chat"
RULE = PermissionUpdate(type="addRules", behavior="allow", destination="session",
                        rules=[PermissionRuleValue("Bash", "git push:*")])


@pytest.fixture()
def rt(tmp_path, monkeypatch, demo_project):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(runtime.budget, "record_cost", lambda *a, **kw: None)
    return runtime.ChannelRuntime(projects.Channel(id=CH, project="demo", label="Demo", cwd=str(tmp_path)), None)


def go(coro):
    """debug: an answer given from a wrong thread is an error, not luck."""
    return asyncio.run(asyncio.wait_for(coro, 20), debug=True)


async def until(cond):
    """Let the loop run until ``cond()`` holds (bounded by go())."""
    while not (got := cond()):
        await asyncio.sleep(0)
    return got


async def card(rt):
    """The request that waits now: its id."""
    return await until(lambda: next(iter(rt.pending), None))


def events(kind=None):
    return [e for e in chatlog.read_events(CH) if kind in (None, e["type"])]


def outcome():
    return events("resolved")[-1]["outcome"]


def ctx(*suggestions, **kw):
    return ToolPermissionContext(suggestions=list(suggestions), **kw)


async def ask(rt, answer, *suggestions, cmd="git push"):
    """The agent wants to run ``cmd``; the user taps ``answer``."""
    t = asyncio.create_task(rt.make_permission_cb()("Bash", {"command": cmd}, ctx(*suggestions)))
    assert rt.answer_permission(await card(rt), answer)
    return await t


# ---- approvals -----------------------------------------------------------------

def test_allow_once(rt):
    res = go(ask(rt, "once", RULE))
    assert isinstance(res, PermissionResultAllow)
    assert res.updated_input == {"command": "git push"} and res.updated_permissions is None
    ev, = events("permission")
    assert ev["tool"] == "Bash" and ev["detail"] == "git push"
    assert ev["can_always"] is True and ev["rules"] == ["Bash(git push:*)"]
    assert outcome() == "einmal erlaubt" and rt.pending == {} and chatlog.open_requests(CH) == []


def test_allow_always_hands_the_suggested_rule_back(rt):
    res = go(ask(rt, "always", RULE))
    assert isinstance(res, PermissionResultAllow) and res.updated_permissions == [RULE]
    assert outcome() == "immer erlaubt"


def test_deny(rt):
    res = go(ask(rt, "deny", RULE))
    assert isinstance(res, PermissionResultDeny) and "denied" in res.message
    assert outcome() == "abgelehnt" and rt.pending == {}


def test_without_a_suggested_rule_the_card_offers_no_always(rt):
    go(ask(rt, "once"))
    ev, = events("permission")
    assert ev["can_always"] is False and ev["rules"] == []


def test_the_card_shows_no_credentials(rt):
    secret = "sk-ant-" + "api03-" + "Zz9" * 12
    go(ask(rt, "deny", cmd=f"curl -H 'x-api-key: {secret}' https://x.invalid"))
    detail = events("permission")[0]["detail"]
    assert secret not in detail and log_redaction.REDACTED in detail


def test_no_answer_is_a_refusal(rt, monkeypatch):
    monkeypatch.setattr(runtime, "APPROVAL_TIMEOUT", 0)
    res = go(rt.make_permission_cb()("Bash", {"command": "x"}, ctx()))
    assert isinstance(res, PermissionResultDeny) and "No response" in res.message
    assert outcome() == "keine Antwort — abgelehnt" and rt.pending == {}
    assert rt.answer_permission(events("permission")[0]["req_id"], "once") is False     # too late


def test_only_the_first_answer_counts(rt):
    async def run():
        t = asyncio.create_task(rt.make_permission_cb()("Bash", {"command": "x"}, ctx()))
        rid = await card(rt)
        assert rt.answer_permission(rid, "deny") is True
        assert rt.answer_permission(rid, "once") is False       # before the agent saw the first
        res = await t
        assert rt.answer_permission(rid, "once") is False       # and after
        return res
    assert isinstance(go(run()), PermissionResultDeny)
    assert len(events("resolved")) == 1


def test_wrong_answers_leave_the_request_open(rt):
    async def run():
        t = asyncio.create_task(rt.make_permission_cb()("Bash", {"command": "x"}, ctx()))
        rid = await card(rt)
        with pytest.raises(ValueError):
            rt.answer_permission(rid, "yes")
        assert rt.answer_permission("unknown", "once") is False
        assert rt.answer_question(rid, [{"selected": [0]}]) is False      # it is no question
        assert not t.done()
        rt.answer_permission(rid, "deny")
        await t
    go(run())


def test_two_requests_at_once_get_their_own_answers(rt):
    async def run():
        cb = rt.make_permission_cb()
        a = asyncio.create_task(cb("Bash", {"command": "a"}, ctx()))
        b = asyncio.create_task(cb("Bash", {"command": "b"}, ctx()))
        await until(lambda: len(rt.pending) == 2)
        ids = {e["detail"]: e["req_id"] for e in events("permission")}
        rt.answer_permission(ids["b"], "once")
        rt.answer_permission(ids["a"], "deny")
        return await a, await b
    a, b = go(run())
    assert isinstance(a, PermissionResultDeny) and isinstance(b, PermissionResultAllow)


def test_an_open_request_ends_with_a_restart(rt):
    async def run():
        t = asyncio.create_task(rt.make_permission_cb()("Bash", {"command": "x"}, ctx()))
        rid = await card(rt)
        new = runtime.ChannelRuntime(rt.ch, None)       # the next process
        new.expire_stale_requests()
        assert new.answer_permission(rid, "once") is False
        assert chatlog.open_requests(CH) == [] and outcome() == runtime.OUTCOME_RESTARTED
        # an approval is not answerable later, unlike a question
        assert await new.answer_expired_question(rid, [{"selected": [0]}]) is False
        t.cancel()
        await t
    go(run())


def test_plain_text_instead_of_a_question_through_the_approval(rt):
    res = go(rt.make_permission_cb()("AskUserQuestion", {}, ctx()))
    assert isinstance(res, PermissionResultDeny) and events() == []


# ---- questions -----------------------------------------------------------------

QUESTIONS = {"questions": [
    {"question": "Which one?", "header": "Pick", "multiSelect": True,
     "options": [{"label": "A", "description": "first"}, {"label": ""}, {"label": "C"}]},
    {"question": "When?", "options": [{"label": "Now"}]}]}


async def _question(rt, answers, tool_input=QUESTIONS):
    t = asyncio.create_task(rt.make_question_hook()(
        {"tool_name": "AskUserQuestion", "tool_input": tool_input}, None, None))
    if answers is not None:
        assert rt.answer_question(await card(rt), answers)
    out = (await t)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"      # the tool never runs, its "refusal" carries the answer
    return out["permissionDecisionReason"]


def test_question_with_options_and_free_text(rt):
    said = go(_question(rt, [{"selected": [0, 1]}, {"selected": [], "text": " tomorrow "}]))
    assert 'Q1 [Pick] "Which one?": A, Option 2' in said
    assert 'Q2 "When?": tomorrow' in said
    ev, = events("question")
    assert ev["questions"][0]["multi"] is True
    assert [o["label"] for o in ev["questions"][0]["options"]] == ["A", "Option 2", "C"]
    assert outcome() == "A, Option 2 | tomorrow" and rt.pending == {}


def test_unanswered_parts_are_named_as_such(rt):
    said = go(_question(rt, [{"selected": [7]}]))        # no such option, second question missing
    assert said.count("(no answer)") == 2 and outcome() == "— | —"


def test_question_without_an_answer_picks_nothing(rt, monkeypatch):
    monkeypatch.setattr(runtime, "APPROVAL_TIMEOUT", 0)
    said = go(_question(rt, None))
    assert "did not answer" in said and "Do NOT pick" in said
    assert outcome() in runtime.EXPIRED_OUTCOMES         # the late answer still works


def test_question_hook_leaves_other_tools_and_empty_calls_alone(rt):
    assert go(rt.make_question_hook()({"tool_name": "Bash"}, None, None)) == {}
    assert "no questions" in go(_question(rt, None, {}))
    assert events() == []


# ---- scope ----------------------------------------------------------------------

@pytest.fixture()
def two_projects(tmp_path, monkeypatch):
    def chan(pid):
        return projects.Channel(id=f"{pid}-chat", project=pid, label=pid, cwd=f"/workspaces/{pid}")
    monkeypatch.setattr(projects, "_registry", {
        pid: projects.Project(id=pid, name=pid, data_dir=tmp_path, team_dir=tmp_path, channels=(chan(pid),))
        for pid in ("demo", "shop")})


@pytest.mark.parametrize("tool, tool_input", [
    ("Read", {"file_path": "/workspaces/shop/.env"}),
    ("Grep", {"path": "/workspaces/shop"}),
    ("NotebookEdit", {"notebook_path": "/workspaces/shop/a.ipynb"}),
    ("Bash", {"command": "docker run -v /workspaces/shop:/x img ls"}),
])
def test_scope_hook_refuses_another_projects_folder(rt, two_projects, tool, tool_input):
    out = go(rt.make_scope_hook()({"tool_name": tool, "tool_input": tool_input}, None, None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "/workspaces/shop" in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert events() == []                               # refused without asking


@pytest.mark.parametrize("d", [
    {"tool_name": "Read", "tool_input": {"file_path": "/workspaces/demo/README.md"}},
    {"tool_name": "Read", "tool_input": {"file_path": "/workspaces/shop-notes/x"}},     # only begins like it
    {"tool_name": "Bash", "tool_input": {"command": "ls"}}, {}, None])
def test_scope_hook_lets_own_work_through(rt, two_projects, d):
    assert go(rt.make_scope_hook()(d, None, None)) == {}


# ---- connectors -------------------------------------------------------------------

async def _mcp(rt, tap):
    t = asyncio.create_task(rt.make_mcp_hook()(
        {"tool_name": "mcp__claude_ai_Mail__send_message", "tool_input": {"to": "x@example.invalid"}}, None, None))
    if tap:
        rt.answer_permission(await card(rt), tap)
    return await t


@pytest.mark.parametrize("tap, allowed", [("once", True), ("deny", False), ("always", False)])
def test_connector_call_runs_only_after_one_tap(rt, tap, allowed):
    rt.ch = projects.Channel(id=CH, project="demo", label="Demo", cwd="/tmp", connectors="ask")
    out = go(_mcp(rt, tap))
    assert (out == {}) is allowed
    assert "x@example.invalid" in events("permission")[0]["detail"]


def test_connector_call_is_refused_when_the_channel_has_them_off_or_the_check_breaks(rt, monkeypatch):
    out = go(_mcp(rt, None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny" and events() == []

    def broken(*a, **kw):
        raise RuntimeError("bug")

    monkeypatch.setattr(runtime.mcp_guard, "classify", broken)
    assert go(_mcp(rt, None))["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---- a whole turn, with a fake agent process -----------------------------------------

class FakeClient:
    """Asks for approval of one command, then answers and ends the turn. Like
    the SDK, it cancels callbacks that still wait when it is interrupted or
    closed. ``silent_stop``: the process goes before it reports the abort."""
    made: list = []
    silent_stop = False
    broken_resume = False

    def __init__(self, options):
        self.options, self.q, self.decision, self.asking = options, asyncio.Queue(), None, None
        FakeClient.made.append(self)

    async def connect(self):
        if self.broken_resume and self.options.resume:
            raise RuntimeError("No conversation found")

    async def query(self, messages):
        async for m in messages:
            self.asking = asyncio.create_task(self._work(m["uuid"]))

    async def _work(self, uuid):
        self.decision = await self.options.can_use_tool("Bash", {"command": "deploy"}, ctx())
        ok = isinstance(self.decision, PermissionResultAllow)
        await self.q.put(AssistantMessage([TextBlock("done" if ok else "not allowed")], "m"))
        await self.q.put(_result(user_message_uuid=uuid))

    async def receive_messages(self):
        while True:
            yield await self.q.get()

    async def _cancel(self):
        if self.asking and not self.asking.done():
            self.asking.cancel()

    async def interrupt(self):
        await self._cancel()
        if not self.silent_stop:
            await self.q.put(_result(terminal_reason="aborted_tools"))

    async def disconnect(self):
        await self._cancel()


def _result(**kw):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                         session_id="s", **kw)


@pytest.fixture()
def agent(rt, monkeypatch):
    monkeypatch.setattr(FakeClient, "made", [])
    monkeypatch.setattr(runtime, "ClaudeSDKClient", FakeClient)
    monkeypatch.setattr(runtime.memory_share, "share", lambda *a: None)
    return FakeClient


@pytest.mark.parametrize("tap, text", [("once", "done"), ("deny", "not allowed")])
def test_turn_waits_for_the_tap(rt, agent, tap, text):
    async def run():
        await rt.submit("deploy it")
        rid = await card(rt)
        assert rt.info()["busy"] and await rt.close_if_idle(0) is False       # never closed under a request
        rt.answer_permission(rid, tap)
        await rt.turn_task
        await rt.drop_client(keep_session=True)
    go(run())
    assert [e["text"] for e in events("assistant")] == [text]
    assert not rt.lock.locked() and events()[-1]["type"] == "turn_end"


def test_every_session_has_the_checks_wired_in(rt, agent):
    async def run():
        await rt.get_client()
        await rt.drop_client()
    go(run())
    o = agent.made[0].options
    hooks = {m.matcher: m for m in o.hooks["PreToolUse"]}
    assert "AskUserQuestion" in hooks and runtime.guard.MATCHER in hooks
    assert {"Bash", "Read", "Write", "Edit", "Grep", "Glob"} <= {
        t for m in hooks for t in m.split("|") if "Grep" in m}
    mcp = hooks[runtime.mcp_guard.MATCHER]
    assert mcp.on_failure == "block" and mcp.timeout > runtime.APPROVAL_TIMEOUT
    assert o.permission_mode == rt.perm and "ScheduleWakeup" in o.disallowed_tools


def test_a_session_that_cannot_be_resumed_starts_fresh(rt, agent, monkeypatch):
    monkeypatch.setattr(agent, "broken_resume", True)
    rt._set_session("old")

    async def run():
        await rt.get_client()
        await rt.drop_client(keep_session=True)
    go(run())
    assert [c.options.resume for c in agent.made] == ["old", None]
    assert "claude" not in rt.state.session_ids


def test_stop_during_an_open_approval_refuses_it(rt, agent):
    async def run():
        await rt.submit("deploy it")
        rid = await card(rt)
        assert await rt.stop() is True
        await rt.turn_task
        await until(lambda: agent.made[0].decision or agent.made[0].asking.done())
        assert rt.answer_permission(rid, "once") is False
        await rt.drop_client(keep_session=True)
    go(run())
    assert not isinstance(agent.made[0].decision, PermissionResultAllow)
    assert rt.pending == {} and chatlog.open_requests(CH) == []
    assert not rt.lock.locked() and "done" not in [e.get("text") for e in events()]


@pytest.mark.parametrize("silent", [False, True])
def test_reset_ends_a_running_turn(rt, agent, monkeypatch, silent):
    """The session may be gone before the agent reports the abort; the turn
    must end all the same, or the chat says "arbeitet …" until a restart."""
    monkeypatch.setattr(agent, "silent_stop", silent)

    async def run():
        await rt.submit("deploy it")
        await card(rt)
        await rt.stop()
        await rt.reset()
        await asyncio.wait_for(rt.turn_task, 5)
        assert (await rt.submit("again")).get("started")
        rt.answer_permission(await card(rt), "once")
        await rt.turn_task
        await rt.drop_client()
    go(run())
    assert not rt.lock.locked() and rt.info()["busy"] is False
    assert not events("error")


# ---- Codex turns -----------------------------------------------------------------------

class FakeProc:
    def __init__(self, rc=0, out="", err="", hang=False):
        self.returncode, self._rc, self._out, self._err = None, rc, out, err
        self.ended = asyncio.Event()
        if not hang:
            self.ended.set()

    async def communicate(self, data=None):
        await self.ended.wait()
        self.returncode = self._rc
        return self._out.encode(), self._err.encode()

    async def wait(self):
        await self.ended.wait()
        return self._rc

    def terminate(self):
        self._rc = -15
        self.ended.set()

    kill = terminate


ANSWER = ('{"type":"thread.started","thread_id":"t2"}\nnoise\n'
          '{"type":"item.completed","item":{"type":"agent_message","text":"hello"}}\n')


@pytest.fixture()
def codex(rt, monkeypatch):
    """``codex.procs``: one factory per expected start; ``codex.calls`` the command lines."""
    ns = SimpleNamespace(procs=[], calls=[])

    async def spawn(*cmd, **kw):
        ns.calls.append(cmd)
        return ns.procs.pop(0)()

    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", spawn)
    rt.state.backend = "codex"
    return ns


def test_codex_turn(rt, codex):
    codex.procs = [lambda: FakeProc(out=ANSWER)]
    go(rt._turn("hi"))
    assert events("assistant")[0]["text"] == "hello"
    assert rt.state.session_ids["codex"] == "t2" and "resume" not in codex.calls[0]


def test_codex_thread_that_cannot_be_resumed_starts_fresh(rt, codex):
    rt._set_session("t1")
    codex.procs = [lambda: FakeProc(rc=1, err="no such thread"), lambda: FakeProc(out=ANSWER)]
    go(rt._turn("hi"))
    assert codex.calls[0][2:4] == ("resume", "t1") and "resume" not in codex.calls[1]
    assert rt.state.session_ids["codex"] == "t2"


def test_codex_failure_is_shown_without_credentials(rt, codex):
    secret = "sk-ant-" + "api03-" + "Zz9" * 12
    codex.procs = [lambda: FakeProc(rc=1, err=f"bad key {secret}")]
    go(rt._turn("hi"))
    text = events("error")[0]["text"]
    assert "Codex failed: bad key" in text and secret not in text
    assert events()[-1]["type"] == "turn_end"


@pytest.mark.parametrize("session", [None, "t1"])
def test_stopping_a_codex_turn_does_not_start_it_again(rt, codex, session):
    if session:
        rt._set_session(session)
    codex.procs = [lambda: FakeProc(hang=True), lambda: FakeProc(out=ANSWER)]

    async def run():
        await rt.submit("deploy it")
        await until(lambda: rt.codex_proc)
        assert await rt.stop()
        await rt.turn_task
    go(run())
    assert len(codex.calls) == 1
    assert rt.state.session_ids.get("codex") == session        # the conversation goes on from there
    assert not events("assistant") and not events("error")


# ---- settings -----------------------------------------------------------------------------

def test_settings_are_stored_and_can_be_cleared(rt):
    info = go(rt.update_settings(backend="codex", model=" gpt-x ", perm="default"))
    assert (info["backend"], info["model"], info["perm"]) == ("codex", "gpt-x", "default")
    again = runtime.ChannelRuntime(rt.ch, None).info()
    assert (again["backend"], again["model"], again["perm"]) == ("codex", "gpt-x", "default")
    info = go(rt.update_settings(model="", perm="", backend=""))
    assert (info["backend"], info["perm"]) == (rt.ch.backend, rt.ch.perm)


@pytest.mark.parametrize("bad", [{"backend": "nope"}, {"backend": "codex", "perm": "root"},
                                 {"model": "x", "perm": "root"}])
def test_a_refused_setting_changes_nothing(rt, bad):
    before = rt.info()
    with pytest.raises(ValueError):
        go(rt.update_settings(**bad))
    assert rt.info() == before and events() == []


def test_settings_are_refused_while_a_turn_runs(rt):
    async def run():
        async with rt.lock:
            with pytest.raises(RuntimeError):
                await rt.update_settings(perm="default")
    go(run())
    assert rt.state.perm is None
