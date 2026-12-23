"""Who may write: the gate decides on the routed path (not on a Host header a
client can choose) and refuses browsers' requests that come from other sites."""

from __future__ import annotations

import importlib
import ipaddress

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

HOST = "team.example.invalid"
SAME, CROSS = {"origin": f"https://{HOST}"}, {"origin": "https://evil.example.invalid"}


def _load(monkeypatch, local: bool = False):
    monkeypatch.setenv("AT_ACCESS_TEAM", "example.cloudflareaccess.com")
    monkeypatch.setenv("AT_ACCESS_AUD", "aud")
    monkeypatch.setenv("AT_BROWSER_VIEWS", '{"demo": "http://browser-demo:6080"}')
    import agent_team.app as mod
    mod = importlib.reload(mod)
    monkeypatch.setattr(mod, "LOCAL", local)
    hits = []

    @mod.app.post("/api/x-write")
    @mod.app.post("/p/{project}/api/notify/{channel}/x-test")
    def write() -> dict:
        hits.append(1)
        return {}

    # before the SPA catch-all (GET only, but keep the order realistic)
    mod.app.router.routes.sort(key=lambda r: getattr(r, "path", "") == "/{path:path}")
    return mod, hits


@pytest.fixture()
def app_mod(monkeypatch):
    mod, hits = _load(monkeypatch)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.invalid")
    return mod, hits


def _user(mod) -> TestClient:
    return TestClient(mod.app, base_url=f"http://{HOST}")   # http: TLS ends at the tunnel


# ---- Host header -------------------------------------------------------------

@pytest.mark.parametrize("host", ["x/healthz?", "x/healthz#", "x/p/demo/api/notify/test?"])
@pytest.mark.parametrize("client", ["none", "internal", "notify"])
def test_host_header_cannot_fake_the_path(monkeypatch, host, client):
    mod, hits = _load(monkeypatch)
    if client != "none":
        monkeypatch.setattr(mod, f"{client.upper()}_NET", ipaddress.ip_network("10.0.0.0/8"))
    c = TestClient(mod.app, client=("10.0.0.5", 4000))
    for path in ("/api/me", "/api/projects", "/api/budget"):
        assert c.get(path, headers={"host": host}).status_code == 403
    assert c.post("/api/x-write", json={}, headers={"host": host}).status_code == 403
    assert hits == []
    assert c.get("/healthz", headers={"host": host}).text == "ok"


# ---- writes with the user's login -------------------------------------------------

@pytest.mark.parametrize("headers", [
    {"sec-fetch-site": "cross-site", "origin": "https://evil.example.invalid"},
    {"sec-fetch-site": "same-site", "origin": "https://shop.example.invalid"},   # sibling subdomain
    {"sec-fetch-site": "cross-site", **SAME},                                    # the browser's word counts
    CROSS, {"origin": "null"}, {"origin": f"https://{HOST}:8443"}, {"origin": f"https://{HOST}.evil.invalid"},
])
@pytest.mark.parametrize("ctype", ["text/plain", "application/json"])
def test_cross_site_post_is_refused(app_mod, headers, ctype):
    mod, hits = app_mod
    r = _user(mod).post("/api/x-write", content='{"text": "do it"}', headers={**headers, "content-type": ctype})
    assert r.status_code == 403 and hits == []


def test_cross_site_order_to_an_agent_never_reaches_the_chat(app_mod, monkeypatch):
    from agent_team.chat import web
    mod, _ = app_mod
    calls = []

    async def fake_forward(*a):
        calls.append(a)
        return {}

    monkeypatch.setattr(web, "_forward", fake_forward)
    monkeypatch.setattr(web, "_channel", lambda c: None)
    body, plain = '{"text": "do it"}', {"content-type": "text/plain"}
    c = _user(mod)
    assert c.post("/api/chat/demo/message", content=body, headers={**plain, **CROSS}).status_code == 403
    assert calls == []
    assert c.post("/api/chat/demo/message", content=body, headers={**plain, **SAME}).status_code == 200
    assert len(calls) == 1


@pytest.mark.parametrize("headers", [{"sec-fetch-site": "same-origin"}, {"sec-fetch-site": "none"}, SAME])
def test_the_apps_own_writes_pass_with_and_without_a_body(app_mod, headers):
    mod, _ = app_mod
    c = _user(mod)
    assert c.post("/api/x-write", headers=headers).status_code == 200      # client.ts send() without a body
    assert c.post("/api/x-write", json={}, headers=headers).status_code == 200


def test_without_browser_headers_only_json(app_mod):
    mod, _ = app_mod
    c = _user(mod)
    assert c.post("/api/x-write", json={}).status_code == 200
    assert c.post("/api/x-write", content="{}", headers={"content-type": "text/plain"}).status_code == 403
    assert c.post("/api/x-write", data={"a": "b"}).status_code == 403
    assert c.post("/api/x-write").status_code == 403


def test_reads_are_not_affected(app_mod):
    mod, _ = app_mod
    assert _user(mod).get("/api/me", headers={"sec-fetch-site": "cross-site"}).status_code == 200


@pytest.mark.parametrize("net", ["INTERNAL_NET", "NOTIFY_NET"])
def test_services_without_browser_headers_work_unchanged(monkeypatch, net):
    from agent_team.chat import web
    mod, _ = _load(monkeypatch)
    monkeypatch.setattr(mod, net, ipaddress.ip_network("10.0.0.0/8"))
    calls = []

    async def fake_forward(*a):
        calls.append(a)
        return {"seq": 1}

    monkeypatch.setattr(web, "_forward", fake_forward)
    monkeypatch.setattr(web, "_channel", lambda c: type("C", (), {"project": "demo"}))
    c = TestClient(mod.app, client=("10.0.0.5", 4000), base_url="http://web:8000")
    for ctype in ("application/json", "text/plain", "application/x-www-form-urlencoded"):
        r = c.post("/p/demo/api/notify/alerts", content='{"text": "disk full"}', headers={"content-type": ctype})
        assert r.status_code == 200, r.text
    assert len(calls) == 3
    # a page open in an agent's browser is no service
    assert c.post("/p/demo/api/notify/alerts", json={"text": "x"}, headers=CROSS).status_code == 403


# ---- local mode ------------------------------------------------------------------

def test_local_mode_refuses_other_pages_and_foreign_hosts(monkeypatch):
    mod, _ = _load(monkeypatch, local=True)
    monkeypatch.setattr(mod, "INTERNAL_PORT", 8701)
    for port in (8700, 8701):   # browser port, agents' port
        c = TestClient(mod.app, client=("127.0.0.1", 4000), base_url=f"http://127.0.0.1:{port}")
        path = "/api/x-write" if port == 8700 else "/p/demo/api/notify/alerts/x-test"
        assert c.post(path, content="{}", headers={"content-type": "text/plain", **CROSS}).status_code == 403
        assert c.post(path, json={}).status_code == 200
        assert c.post(path, headers={"origin": f"http://127.0.0.1:{port}"}).status_code == 200
        # DNS rebinding: the site's own name resolves to 127.0.0.1
        rebound = {"host": f"evil.example.invalid:{port}", "origin": f"http://evil.example.invalid:{port}"}
        assert c.post(path, json={}, headers=rebound).status_code == 403
        assert c.get("/p/demo/api/tasks", headers=rebound).status_code == 403
    c = TestClient(mod.app, client=("127.0.0.1", 4000), base_url="http://localhost:8700")
    assert c.get("/api/me").json() == {"user": "local", "logout": None}


# ---- WebSocket -------------------------------------------------------------------

def _ws_close_code(c: TestClient, headers: dict) -> int:
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect("/browser/demo/websockify", headers=headers):
            pass
    return e.value.code


def test_browser_view_socket_only_from_the_app(app_mod, monkeypatch):
    import websockets.asyncio.client as ws_client
    mod, _ = app_mod

    async def no_upstream(*a, **k):
        raise OSError("no browser here")

    monkeypatch.setattr(ws_client, "connect", no_upstream)
    c = _user(mod)
    host = {"host": HOST}
    for bad in ({}, CROSS, {"origin": "null"}, {"origin": "https://shop.example.invalid"}):
        assert _ws_close_code(c, {**host, **bad}) == 1008
    assert _ws_close_code(c, {**host, **SAME}) == 1011   # past the check, upstream missing


def test_local_socket_refuses_rebinding(monkeypatch):
    mod, _ = _load(monkeypatch, local=True)

    def ws(host: str):
        scope = {"type": "websocket", "path": "/", "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8700),
                 "headers": [(b"host", host.encode()), (b"origin", f"http://{host}".encode())]}
        return mod.HTTPConnection(scope)

    assert mod._ws_user(ws("127.0.0.1:8700")) == "local" and mod._ws_user(ws("[::1]:8700")) == "local"
    assert mod._ws_user(ws("evil.example.invalid:8700")) is None
