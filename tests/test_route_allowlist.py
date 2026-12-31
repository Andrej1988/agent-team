"""Who may call which route — every single one.

Agents (worker, scouts, chat and stage agents) sit on the internal network
and reach ``/p/<project>/api/`` without a login, so a new endpoint there is
open to them unless its handler refuses. Each route of the app is therefore
listed here in exactly one group; a route that is in none fails
``test_every_route_is_in_exactly_one_group``. Adding one is a decision:

* ``USER_ONLY``   — agents get 403 (by the access gate or by the handler)
* ``AGENT_OK``    — agents may call it, no matter whose task it is
* ``CONDITIONAL`` — agents may call it, but not in every case

The lists pin what the app does today, they do not say it should stay so.
"""

from __future__ import annotations

import dataclasses
import importlib
import json

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import agent_team.app as app_mod
from agent_team import projects
from agent_team.chat import web as chat_web
from agent_team.tasks import db, mirror
from agent_team.tasks import router as tasks_router

T = "/p/{project}/api/tasks"
HEX = "a" * 32
AGENT = {"x-test-client": "internal"}
NOTIFY = {"x-test-client": "notify"}
USER = {"sec-fetch-site": "same-origin"}


# ---- states a task can be in -------------------------------------------------

def _plan(roles):
    body = {"exit_criteria": ["tests green"], "max_rounds": 3, "max_stages": 12, "budget_usd": None,
            "stages": [{"role": r, "goal": "g"} for r in roles], "rationale": "because", "conclusion": None}
    return f"# Plan\n```json\n{json.dumps(body)}\n```\n"


def _result(verdict="pass", **extra):
    body = {"verdict": verdict, "summary": "ok", "findings": [], "questions": [], "artifacts": [],
            "next_hint": "", **extra}
    return f"# Stage result\n```json\n{json.dumps(body)}\n```\n"


def new():
    """A task of the user (no scout / follow-up mark in its details)."""
    return db.create_task("Aufgabe des Users", "details", 2, ["demo-monitoring"])["id"]


def idea():
    return db.create_task("Idee", "x\n\n(Folge-Task von #1)", 2, [])["id"]


def refining():
    tid = new()
    assert db.request_refine(tid)["status"] == "refining"
    return tid


def refined():
    tid = refining()
    assert db.complete_refine(tid, "# Refined spec\nx")["status"] == "refined"
    assert db.set_session_id(tid, "s-1", "claude")
    return tid


def done():
    tid = new()
    assert db.mark_done(tid)["status"] == "done"
    return tid


def backlog():
    tid = new()
    assert db.move_to_backlog(tid)["status"] == "backlog"
    return tid


def planning():
    tid = new()
    assert db.request_plan(tid)["status"] == "planning"
    return tid


def planned(roles=("implementation-engineer", "test-engineer")):
    tid = planning()
    assert db.complete_plan(tid, _plan(roles))["status"] == "plan_ready"
    return tid


def running():
    tid = planned()
    assert db.request_next_stage(tid)["status"] == "running"
    return tid


def stopped():
    tid = running()
    assert db.stop_pipeline(tid)["status"] == "blocked"
    return tid


def limited():
    tid = running()
    db.fail_stage(tid, 1, 1, "usage limit reached")
    return tid


def asking(**extra):
    tid = planned(["quant"])
    db.request_next_stage(tid)
    assert db.complete_stage(tid, 1, 1, _result("needs_input", questions=["A oder B?"], **extra))["status"] \
        == "awaiting_input"
    return tid


def asking_with_options():
    return asking(options=["Ja, löschen", "Nein"])


def before_release():
    """implementation and review are done, stage 3 is a release stage."""
    tid = planned(["implementation-engineer", "integration-ops"])
    for seq in (1, 2):
        db.request_next_stage(tid)
        assert db.complete_stage(tid, seq, 1, _result())["status"] == "plan_ready"
    assert db.get_stage(tid, 3)["role"] == "integration-ops"
    return tid


def rated_by_user():
    tid = new()
    assert db.set_complexity(tid, "hoch", "Du", by="user")
    return tid


AUTOCLOSE = {"did": "x", "why": "y", "open": {"decision": [], "check_later": [], "leftover": []}}


def closeable():
    from test_autoclose import finished
    return finished()


# ---- the groups --------------------------------------------------------------

# Agents: 403 from the handler. (state, body) of a call the user may make.
USER_ONLY = {
    ("DELETE", T + "/{task_id}"): (new, None),
    ("POST", T + "/{task_id}/apply"): (new, None),
    ("POST", T + "/{task_id}/plan"): (new, None),
    ("PUT", T + "/{task_id}/plan"): (planned, {"stages": [{"role": "implementation-engineer", "goal": "x"}]}),
    ("POST", T + "/{task_id}/resume"): (stopped, None),
    ("POST", T + "/{task_id}/stages/{seq}/skip"): (planned, None),
    ("POST", T + "/{task_id}/stages/{seq}/answer-option"): (asking_with_options, {"index": 0, "attempt": 1}),
    ("POST", T + "/{task_id}/autopilot"): (planned, {"level": "off"}),
    ("POST", "/p/{project}/api/scouts/{sid}/run"): (None, None),
    ("POST", "/p/{project}/api/watchdog/dismiss/{key}"): (None, None),
}

# Agents: 403 from the access gate, these are outside /p/<project>/api/.
OUTSIDE_THE_PROJECT_API = {
    ("GET", "/api/me"), ("GET", "/api/version"), ("GET", "/manifest.webmanifest"), ("GET", "/sw.js"),
    ("GET", "/api/push/key"), ("POST", "/api/push/subscribe"), ("POST", "/api/push/test"),
    ("GET", "/api/chat/channels"), ("GET", "/api/chat/new-options"), ("POST", "/api/chat/custom"),
    ("GET", "/api/chat/{channel}"), ("GET", "/api/chat/{channel}/events"), ("GET", "/api/chat/{channel}/stream"),
    ("POST", "/api/chat/{channel}/read"), ("POST", "/api/chat/idea"), ("POST", "/api/chat/{channel}/check"),
    ("POST", "/api/chat/{channel}/archive"), ("POST", "/api/chat/{channel}/delete"),
    ("GET", "/api/chat/{channel}/containers"), ("POST", "/api/chat/{channel}/containers/{action}"),
    ("POST", "/api/chat/{channel}/{action}"), ("POST", "/api/chat/{channel}/{kind}/{req_id}"),
    ("GET", "/api/chat-models"), ("GET", "/api/claude-auth"), ("POST", "/api/claude-auth/{action}"),
    ("GET", "/api/service-channels"), ("POST", "/api/service/{channel}/command"),
    ("GET", "/api/deploy"), ("POST", "/api/deploy"), ("POST", "/api/deploy/force"),
    ("GET", "/api/system/containers"), ("GET", "/api/system/logs/{name}"), ("GET", "/api/system/logs/{name}/stream"),
    ("GET", "/api/system/docker/containers"), ("GET", "/api/system/docker/disk"),
    ("GET", "/api/system/host"), ("GET", "/api/system/host/{kind}"),
    ("GET", "/api/browser"), ("GET", "/browser/{project}/{path:path}"),
    ("GET", "/api/projects"), ("GET", "/api/lead-autopilot/{project}"), ("POST", "/api/lead-autopilot/{project}"),
    ("GET", "/api/budget"), ("POST", "/api/budget/config"), ("POST", "/api/budget/probe"),
    ("GET", "/api/inbox"), ("GET", "/api/inbox/channels"), ("POST", "/api/inbox/channels/{channel}"),
    ("GET", "/{path:path}"),
    ("MOUNT", "/static"),
    ("WS", "/browser/{project}/websockify"),
}

# (state, body, status an agent gets today)
AGENT_OK = {
    ("GET", T): (None, None, 200),
    ("GET", T + "/worker-defaults"): (None, None, 200),
    ("GET", T + "/auth/claude"): (None, None, 200),
    ("POST", T + "/auth/claude"): (None, None, 200),
    ("POST", T + "/auth/claude/code"): (None, {"id": HEX, "code": "c"}, 409),      # no login is waiting
    ("POST", T + "/auth/claude/cancel"): (None, {"id": HEX}, 200),
    ("GET", T + "/models"): (None, None, 200),
    ("POST", T + "/models/upgrade"): (None, None, 504),                           # nobody answers here
    ("GET", T + "/roles"): (None, None, 200),
    ("GET", T + "/releases"): (None, None, 200),
    ("GET", T + "/role-stats"): (None, None, 200),
    ("GET", T + "/board"): (None, None, 200),
    ("GET", T + "/closeout"): (None, None, 200),
    ("GET", T + "/startable"): (None, None, 200),
    ("GET", T + "/{task_id}"): (new, None, 200),
    ("PATCH", T + "/{task_id}"): (new, {"title": "anders"}, 200),
    ("GET", T + "/{task_id}/auth-error"): (new, None, 200),
    ("GET", T + "/{task_id}/containers"): (new, None, 200),
    ("POST", T + "/{task_id}/containers/{action}"): (new, None, 200),
    ("POST", T + "/{task_id}/refine"): (new, None, 200),
    ("POST", T + "/{task_id}/refine/complete"): (refining, {"refined_spec": "# Refined spec\nx"}, 200),
    ("POST", T + "/{task_id}/refine/fail"): (refining, {"error": "x"}, 200),
    ("POST", T + "/{task_id}/reopen"): (done, None, 200),
    ("POST", T + "/{task_id}/backlog"): (new, None, 200),
    ("POST", T + "/{task_id}/propose"): (new, {"note": "lohnt sich"}, 200),
    ("GET", T + "/{task_id}/actions"): (new, None, 200),
    ("POST", T + "/{task_id}/summary"): (new, {"text": "kurz"}, 200),
    ("POST", T + "/{task_id}/summary/request"): (new, None, 200),
    ("POST", T + "/{task_id}/offer"): (new, {"text": "so?", "actions": ["start"]}, 200),
    ("POST", T + "/{task_id}/park"): (new, {"reason": "später"}, 200),
    ("POST", T + "/{task_id}/restore"): (backlog, None, 200),
    ("GET", T + "/{task_id}/changes"): (new, None, 200),
    ("POST", T + "/{task_id}/apply/taken"): (new, {"stamp": "1.0"}, 409),          # no tap is waiting
    ("POST", T + "/{task_id}/done"): (new, None, 200),
    ("POST", T + "/{task_id}/event/{kind}"): (refining, {"event": "text", "text": "x"}, 204),
    ("POST", T + "/{task_id}/limit_reached"): (refining, {"error": "x", "kind": "refine"}, 200),
    ("POST", T + "/{task_id}/session"): (new, {"session_id": "s"}, 204),
    ("POST", T + "/{task_id}/reply"): (refined, {"text": "und?"}, 200),
    ("GET", T + "/{task_id}/cost"): (new, None, 200),
    ("GET", T + "/{task_id}/stream/{kind}"): (new, None, 200),
    ("GET", T + "/{task_id}/stages"): (planned, None, 200),
    ("POST", T + "/{task_id}/plan/retry"): (running, None, 409),                   # nothing failed
    ("POST", T + "/{task_id}/plan/complete"): (planning, {"text": _plan(["quant"])}, 200),
    ("POST", T + "/{task_id}/plan/fail"): (planning, {"error": "x"}, 200),
    ("POST", T + "/{task_id}/stages/{seq}/complete"): (running, {"attempt": 1, "output": _result()}, 200),
    ("POST", T + "/{task_id}/stages/{seq}/fail"): (running, {"attempt": 1, "error": "x"}, 200),
    ("POST", T + "/{task_id}/stages/{seq}/session"): (running, {"attempt": 1, "session_id": "s"}, 204),
    ("POST", T + "/{task_id}/stop"): (running, None, 200),
    # records a guess, changes no task (tests/test_decide.py)
    ("POST", T + "/{task_id}/would_answer"): (
        asking, {"data": "x", "why": "y", "touches": [], "updated_at": "older stop"}, 409),
    ("GET", "/p/{project}/api/scouts"): (None, None, 200),
    ("POST", "/p/{project}/api/scouts/{sid}/run/taken"): (None, {"stamp": "1.0"}, 409),   # no tap is waiting
    ("GET", "/p/{project}/api/watchdog"): (None, None, 200),
    ("GET", "/p/{project}/api/budget"): (None, None, 200),
    ("POST", "/p/{project}/api/budget/sample"): (None, {"info": {}}, 200),
    ("POST", "/p/{project}/api/notify/{channel}"): (None, {"text": "x"}, 200),
    ("POST", "/p/{project}/api/service/{channel}/send"): (None, {"text": "x"}, 200),
    ("GET", "/p/{project}/api/service/{channel}/commands"): (None, None, 200),
    ("POST", "/p/{project}/api/service/{channel}/menu"): (None, {"commands": []}, 200),
}

# (refused: state, body, status) and (allowed: state, body, status)
CONDITIONAL = {
    # not a task much like a recent one (unless it says it means it)
    ("POST", T): ((new, {"title": "Aufgabe des Users"}, 409), (new, {"title": "Ganz anderes Thema"}, 201)),
    # an estimate; never over the user's choice
    ("POST", T + "/{task_id}/complexity"): ((rated_by_user, {"complexity": "niedrig"}, 409),
                                            (new, {"complexity": "niedrig"}, 200)),
    # only ideas of agents, not the user's tasks
    ("POST", T + "/{task_id}/merge"): ((new, {"into": 1}, 403), (idea, {"into": 1}, 200)),
    ("POST", T + "/{task_id}/close"): ((new, None, 403), (idea, None, 200)),
    # only a finished task that passes every check (tests/test_autoclose.py has them one by one)
    ("POST", T + "/{task_id}/autoclose"): ((done, AUTOCLOSE, 409), (closeable, AUTOCLOSE, 200)),
    # switched off (tests/test_autostart.py has the checks)
    ("POST", T + "/{task_id}/autostart"): ((new, {"note": "x", "updated_at": "x"}, 409),
                                           (new, {"note": "x", "updated_at": "x"}, 409)),
    # not a release stage
    ("POST", T + "/{task_id}/stages/next"): ((before_release, {"seq": 3}, 403), (planned, {"seq": 1}, 200)),
    # not where options are offered (or a release stage asks)
    ("POST", T + "/{task_id}/stages/{seq}/answer"): ((asking_with_options, {"text": "ja"}, 403),
                                                     (asking, {"text": "ja"}, 200)),
    # not what the user stopped
    ("POST", T + "/{task_id}/stages/{seq}/retry"): ((stopped, None, 403), (limited, None, 200)),
}

PUBLIC = {("GET", "/healthz")}

# What a sender on the notify network reaches; everything else is 403.
NOTIFY_OK = {
    ("POST", "/p/{project}/api/notify/{channel}"),
    ("POST", "/p/{project}/api/service/{channel}/send"),
    ("GET", "/p/{project}/api/service/{channel}/commands"),
    ("POST", "/p/{project}/api/service/{channel}/menu"),
}

GROUPS = {"USER_ONLY": set(USER_ONLY), "OUTSIDE_THE_PROJECT_API": OUTSIDE_THE_PROJECT_API,
          "AGENT_OK": set(AGENT_OK), "CONDITIONAL": set(CONDITIONAL), "PUBLIC": PUBLIC}
HTTP = sorted(r for g in GROUPS.values() for r in g if r[0] not in ("MOUNT", "WS"))


def _id(route):
    return f"{route[0]} {route[1]}" if isinstance(route, tuple) else None


# ---- calling them ------------------------------------------------------------

@pytest.fixture()
def client(monkeypatch, tmp_path, demo_project):
    """The app with its three kinds of callers chosen by header, and nothing
    behind it: no chat service, no docker, no worker, no waiting."""
    db._ensured.clear()
    monkeypatch.setattr(db, "DEFAULT_AUTOPILOT", "off")
    monkeypatch.setattr(db, "budget_gate", lambda: (True, ""), raising=False)
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    p = dataclasses.replace(demo_project, channels=(
        projects.Channel(id="demo-lead", project="demo", label="Lead", cwd="/tmp", lead=True),
        projects.Channel(id="demo-bot", project="demo", label="Bot", cwd="/tmp", service=True)))
    projects.register(p)
    monkeypatch.setattr(app_mod, "LOCAL", False)
    monkeypatch.setattr(app_mod, "_jwks", object())
    monkeypatch.setattr(app_mod, "access_identity", lambda r: "me@example.com")
    monkeypatch.setattr(app_mod, "_internal_client", lambda r: r.headers.get("x-test-client") == "internal")
    monkeypatch.setattr(app_mod, "_notify_client", lambda r: r.headers.get("x-test-client") == "notify")

    async def forward(method, path, body=None):
        return {"seq": 1}

    async def one_frame(*a, **kw):
        yield b"event: hello\ndata: {}\n\n"

    monkeypatch.setattr(chat_web, "_forward", forward)
    monkeypatch.setattr(mirror, "_post", lambda *a, **kw: None)
    monkeypatch.setattr(mirror, "forward_event", lambda *a, **kw: None)
    monkeypatch.setattr(tasks_router, "_tail_jsonl", one_frame)
    monkeypatch.setattr(tasks_router, "_UPGRADE_WAIT_S", 0.0)
    with projects.use(p):
        yield TestClient(app_mod.app)


def _call(client, route, state, body, headers):
    method, path = route
    tid = state() if state else 1
    url = path.replace(":path}", "}").format(
        project="demo", task_id=tid, seq=1, sid="lead", key="k", action="pause", kind="refine",
        channel="demo-bot", name="x", req_id="r", path="x")
    return client.request(method, url, json=body, headers=headers)


# ---- the tests ---------------------------------------------------------------

def _app_routes():
    # A fresh app: other test files add routes of their own to the one in use.
    out = []
    for r in importlib.reload(app_mod).app.routes:
        kind = type(r).__name__
        if kind == "Mount":
            if r.path != "/assets":            # only there when the frontend is built
                out.append(("MOUNT", r.path))
        elif "WebSocket" in kind:
            out.append(("WS", r.path))
        else:
            out += [(m, r.path) for m in r.methods if m != "HEAD"]
    return out


def test_every_route_is_in_exactly_one_group():
    listed = [r for g in GROUPS.values() for r in g]
    assert len(listed) == len(set(listed)), "a route is in two groups"
    routes = set(_app_routes())
    unlisted = sorted(routes - set(listed))
    assert not unlisted, (
        f"new route(s) without a group: {unlisted}. Agents reach everything under /p/<project>/api/ — decide "
        "whether they may call it, refuse them in the handler if not (_user_only), and list it in this file.")
    assert not sorted(set(listed) - routes), "listed here but gone from the app"


def test_only_project_routes_are_open_to_agents():
    for group in (USER_ONLY, AGENT_OK, CONDITIONAL):
        assert all(path.startswith("/p/{project}/api/") for _, path in group)
    assert not [p for _, p in OUTSIDE_THE_PROJECT_API if p.startswith("/p/")]


@pytest.mark.parametrize("route", sorted(USER_ONLY), ids=_id)
def test_user_only(client, route):
    state, body = USER_ONLY[route]
    r = _call(client, route, state, body, AGENT)
    assert r.status_code == 403, r.text
    # the same call by the user gets past the check
    r = _call(client, route, state, body, USER)
    assert r.status_code not in (403, 422), r.text


def test_agents_stay_inside_the_project_api(client):
    got = {}
    for route in HTTP:
        if route in OUTSIDE_THE_PROJECT_API:
            r = _call(client, route, None, None, AGENT)
            got[route] = (r.status_code, r.text)
    assert {r: v for r, v in got.items() if v != (403, "forbidden")} == {}


def test_static_files_and_browser_view_are_closed_to_agents(client, monkeypatch):
    assert client.get("/static/sw.js", headers=AGENT).status_code == 403
    assert client.get("/static/sw.js", headers=USER).status_code == 200
    monkeypatch.setenv("AT_BROWSER_VIEWS", '{"demo": "http://browser.invalid"}')
    monkeypatch.setattr(app_mod.browser_view, "ws_user", app_mod._ws_user)
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect("/browser/demo/websockify",
                                      headers={**AGENT, "origin": "http://testserver"}):
            pass
    assert e.value.code == 1008


@pytest.mark.parametrize("route", sorted(AGENT_OK), ids=_id)
def test_agent_ok(client, route):
    state, body, status = AGENT_OK[route]
    r = _call(client, route, state, body, AGENT)
    assert r.status_code == status, r.text


@pytest.mark.parametrize("route", sorted(CONDITIONAL), ids=_id)
def test_conditional(client, route):
    new()          # task 1: something to merge into
    for state, body, status in CONDITIONAL[route]:
        r = _call(client, route, state, body, AGENT)
        assert r.status_code == status, r.text


def test_notify_senders_reach_only_their_routes(client):
    got = {}
    for route in HTTP:
        if route not in PUBLIC and route not in NOTIFY_OK:
            r = _call(client, route, None, None, NOTIFY)
            got[route] = (r.status_code, r.text)
    assert {r: v for r, v in got.items() if v != (403, "forbidden")} == {}
    for route in NOTIFY_OK:
        r = _call(client, route, None, AGENT_OK[route][1], NOTIFY)
        assert r.status_code == 200, (route, r.text)
