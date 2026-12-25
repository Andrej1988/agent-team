"""The chat service's routes: closed without the token, and each one passes
on to the channel's runtime what the app sent (no agent, no network)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

pytest.importorskip("claude_agent_sdk")  # chat image

from agent_team import projects  # noqa: E402
from agent_team.chat import auth, server  # noqa: E402
from agent_team.chat import log as chatlog  # noqa: E402
from agent_team.chat.runtime import ChannelRuntime  # noqa: E402

TOKEN = "0123456789abcdef-test-token"
CH = "demo-chat"


@pytest.fixture()
def rt(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(auth, "_token", TOKEN)
    monkeypatch.setattr(server, "AUTH_DIR", tmp_path / "_auth")
    r = ChannelRuntime(projects.Channel(id=CH, project="demo", label="Demo", cwd="/tmp"), None)
    monkeypatch.setattr(server, "runtimes", {CH: r})
    return r


def serve(scenario, token=TOKEN):
    """Run ``scenario(client)`` in the service's own event loop. Debug mode:
    touching the loop from another thread is an error there."""
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://chat",
                                     headers={auth.HEADER: token} if token else {}) as c:
            return await asyncio.wait_for(scenario(c), 20)
    return asyncio.run(run(), debug=True)


def call(method, path, body=None, token=TOKEN):
    async def one(c):
        return await c.request(method, path, json=body)
    return serve(one, token)


def events(kind):
    return [e for e in chatlog.read_events(CH) if e["type"] == kind]


async def until(cond):
    while not (got := cond()):
        await asyncio.sleep(0)
    return got


# ---- the token ------------------------------------------------------------------

def _routes():
    return [(m, r.path) for r in server.app.routes for m in getattr(r, "methods", ()) if m != "HEAD"]


@pytest.mark.parametrize("token", [None, "wrong"])
def test_no_route_works_without_the_token(rt, token):
    async def run(c):
        return {(m, p): (await c.request(m, p.format(channel=CH, req_id="r", action="pause"), json={})).status_code
                for m, p in _routes()}
    got = serve(run, token)
    assert got.pop(("GET", "/healthz")) == 200
    assert len(got) > 15 and set(got.values()) == {403}
    assert chatlog.read_events(CH) == []


def test_without_a_configured_token_everything_is_refused(rt, monkeypatch):
    monkeypatch.setattr(auth, "_token", "")
    assert call("GET", "/channels", token="").status_code == 503


def test_an_unknown_channel_is_not_found(rt):
    assert call("GET", "/channels/nope").status_code == 404
    assert call("POST", "/channels/nope/message", {"text": "x"}).status_code == 404


# ---- approvals and questions ------------------------------------------------------

@pytest.mark.parametrize("decision", ["once", "always", "deny"])
def test_permission(rt, decision):
    async def run(c):
        t = asyncio.create_task(rt.ask_approval("Bash", "t", "d"))
        rid = await until(lambda: next(iter(rt.pending), None))
        url = f"/channels/{CH}/permission/{rid}"
        assert (await c.post(url, json={"decision": "maybe"})).status_code == 400
        assert not t.done()
        assert (await c.post(url, json={"decision": decision})).status_code == 200
        got = await t
        assert (await c.post(url, json={"decision": "once"})).status_code == 409      # second tap
        return got
    assert serve(run) == decision


def test_question(rt):
    async def run(c):
        t = asyncio.create_task(rt.make_question_hook()({"tool_name": "AskUserQuestion", "tool_input": {
            "questions": [{"question": "A or B?", "options": [{"label": "A"}, {"label": "B"}]}]}}, None, None))
        rid = await until(lambda: next(iter(rt.pending), None))
        url = f"/channels/{CH}/question/{rid}"
        assert (await c.post(url, json={"answers": [{"selected": [1]}]})).status_code == 200
        out = await t
        assert (await c.post(url, json={"answers": [{"selected": [0]}]})).status_code == 409
        return out["hookSpecificOutput"]["permissionDecisionReason"]
    assert '"A or B?": B' in serve(run)


# ---- messages, settings, stop, reset ------------------------------------------------

def test_message(rt, monkeypatch):
    got = []

    async def turn(prompt):
        got.append(prompt)

    monkeypatch.setattr(rt, "_turn", turn)

    async def run(c):
        r = await c.post(f"/channels/{CH}/message", json={"text": "hallo", "quote": "alt"})
        await rt.turn_task
        return r
    r = serve(run)
    assert r.json() == {"started": True} and "hallo" in got[0] and "alt" in got[0]
    assert events("user")[0]["text"] == "hallo"
    assert call("POST", f"/channels/{CH}/message", {"text": "  "}).status_code == 400
    assert call("POST", f"/channels/{CH}/message",
                {"text": "x", "images": [{"name": "a.png", "data": "abcde"}]}).status_code == 400
    assert len(got) == 1


def test_settings(rt):
    r = call("POST", f"/channels/{CH}/settings", {"perm": "default"})
    assert r.status_code == 200 and r.json()["perm"] == "default"
    assert call("POST", f"/channels/{CH}/settings", {"perm": "root"}).status_code == 400

    async def busy(c):
        async with rt.lock:
            return await c.post(f"/channels/{CH}/settings", json={"perm": "acceptEdits"})
    assert serve(busy).status_code == 409
    assert rt.perm == "default"


def test_stop_and_reset(rt):
    assert call("POST", f"/channels/{CH}/stop").json() == {"stopped": False}         # nothing runs
    rt._set_session("s1")
    assert call("POST", f"/channels/{CH}/reset").status_code == 200
    assert rt.state.session_ids == {} and "zurückgesetzt" in events("system")[-1]["text"]


def test_autopilot(rt):
    url = f"/channels/{CH}/autopilot"
    assert call("POST", url, {"on": True}).json()["on"] is True and rt.state.autopilot["on"]
    assert call("POST", url, {"on": False}).json()["on"] is False
    rt.ch = projects.Channel(id=CH, project="demo", label="Lead", cwd="/tmp", lead=True)
    assert call("POST", url, {"on": True}).status_code == 400           # not in a lead chat
    assert not rt.state.autopilot["on"]


def test_containers_action_is_pause_or_resume(rt, monkeypatch):
    got = []

    async def paused(on):
        got.append(on)
        return {}

    monkeypatch.setattr(rt, "set_containers_paused", paused)
    for action, status in (("pause", 200), ("resume", 200), ("kill", 404)):
        assert call("POST", f"/channels/{CH}/containers/{action}").status_code == status
    assert got == [True, False]


# ---- alerts, feed, commands -----------------------------------------------------------

def test_alert_is_redacted_and_keeps_its_buttons(rt):
    secret = "sk-ant-" + "api03-" + "Zz9" * 12
    r = call("POST", f"/channels/{CH}/alert", {
        "text": f"key {secret}", "level": "info", "buttons": [[{"label": "Los", "data": "go"}], []]})
    assert r.status_code == 200
    ev, = events("alert")
    assert secret not in json.dumps(ev) and ev["level"] == "info"
    assert [[b["data"] for b in row] for row in ev["buttons"]] == [["go"]]
    assert call("POST", f"/channels/{CH}/alert", {"text": "x", "level": "loud"}).status_code == 422


def test_feed_and_command_only_where_they_belong(rt, monkeypatch):
    assert call("POST", f"/channels/{CH}/feed", {"type": "assistant", "text": "x"}).status_code == 400
    assert call("POST", f"/channels/{CH}/command", {"text": "go"}).status_code == 400
    assert chatlog.read_events(CH) == []
    rt.ch = projects.Channel(id=CH, project="demo", label="Lead", cwd="/tmp", lead=True, task_id=1)
    assert call("POST", f"/channels/{CH}/feed",
                {"type": "assistant", "text": "x", "author": "quant"}).json()["author"] == "quant"
    assert call("POST", f"/channels/{CH}/command", {"text": "start:1", "label": "Los", "button_seq": 1}).status_code == 200
    assert events("resolved")[0]["req_id"] == "card:1"         # the card's buttons stay disabled


# ---- Claude login -------------------------------------------------------------------------

def _login(status, **kw):
    server.AUTH_DIR.mkdir(parents=True, exist_ok=True)
    (server.AUTH_DIR / "claude-login.result.json").write_text(
        json.dumps({"id": "a" * 32, "status": status, "expires_at": server.time.time() + 60, **kw}))


def test_login_code_only_for_the_login_that_waits(rt):
    body = {"id": "a" * 32, "code": "abc#def"}
    code = server.AUTH_DIR / "claude-login.code"
    assert call("POST", "/auth/claude/code", body).status_code == 409                # none started
    _login("awaiting_code", expires_at=1)
    assert call("POST", "/auth/claude/code", body).status_code == 409                # expired
    _login("awaiting_code")
    assert call("POST", "/auth/claude/code", {**body, "id": "b" * 32}).status_code == 409
    assert call("POST", "/auth/claude/code", {**body, "code": "a b; rm"}).status_code == 422
    assert not code.exists()
    assert call("POST", "/auth/claude/code", body).status_code == 200
    assert json.loads(code.read_text()) == body and code.stat().st_mode & 0o077 == 0


def test_login_cancel(rt):
    cancel = server.AUTH_DIR / "claude-login.cancel"
    _login("success")
    assert call("POST", "/auth/claude/cancel").status_code == 200 and not cancel.exists()
    _login("awaiting_code")
    call("POST", "/auth/claude/cancel")
    assert json.loads(cancel.read_text()) == {"id": "a" * 32}


# ---- start of the service --------------------------------------------------------------------

def test_a_restart_closes_what_the_old_process_left_open(rt, monkeypatch):
    rt.log.append("busy", busy=True)
    rt.log.append("permission", req_id="p1", tool="Bash")
    monkeypatch.setattr(server.projects, "all_channels", lambda: [rt.ch])
    monkeypatch.setattr(server, "runtimes", {})

    async def run():
        async with server.lifespan(server.app):
            assert list(server.runtimes) == [CH]
            assert chatlog.open_requests(CH) == []
            assert server.runtimes[CH].answer_permission("p1", "once") is False
    asyncio.run(asyncio.wait_for(run(), 20))
    assert events("busy")[-1]["busy"] is False
