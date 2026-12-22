"""The chat service takes orders only with the token it shares with the web app."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import httpx
import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from agent_team import inbox, log_redaction
from agent_team.chat import auth, web
from agent_team.tasks import mirror

TOKEN = "0123456789abcdef-test-token"


@pytest.fixture()
def with_token(monkeypatch):
    monkeypatch.setattr(auth, "_token", TOKEN)


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(auth.RequireToken)

    @app.get("/healthz")
    @app.post("/healthz")
    @app.post("/channels/x/message")
    def ok() -> dict:
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(sock: WebSocket) -> None:
        await sock.accept()
        await sock.close()

    return app


def test_every_request_needs_the_token(with_token):
    c = TestClient(_app())
    assert c.get("/healthz").status_code == 200
    assert c.post("/healthz").status_code == 403
    for headers in ({}, {auth.HEADER: ""}, {auth.HEADER: "wrong"}, {auth.HEADER: TOKEN + "x"},
                    {auth.HEADER: b"\xff\xfe"}, {"host": "x/healthz?"}):
        assert c.post("/channels/x/message", headers=headers).status_code == 403
    assert c.post("/channels/x/message", headers=auth.headers()).status_code == 200
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws"):
            pass
    with c.websocket_connect("/ws", headers=auth.headers()):
        pass


def test_no_token_configured_fails_closed(monkeypatch):
    monkeypatch.setattr(auth, "_token", "")
    monkeypatch.delenv(auth.ENV, raising=False)
    c = TestClient(_app())
    assert c.get("/healthz").status_code == 200
    lines = []
    monkeypatch.setattr(auth.log, "warning", lambda msg, *a: lines.append(msg % a))
    r = c.post("/channels/x/message", headers={auth.HEADER: ""})
    assert r.status_code == 503 and "AT_CHAT_TOKEN" in r.json()["detail"]
    assert len(lines) == 1 and "AT_CHAT_TOKEN" in lines[0]


def test_token_leaves_the_environment_and_the_logs(monkeypatch):
    monkeypatch.setattr(auth, "_token", "")
    monkeypatch.setenv(auth.ENV, f" {TOKEN} ")
    assert auth.headers() == {auth.HEADER: TOKEN}
    assert auth.ENV not in os.environ
    child = subprocess.run([sys.executable, "-c", "import os; print(dict(os.environ))"],
                           capture_output=True, text=True).stdout
    assert TOKEN not in child
    assert TOKEN not in log_redaction.redact(f"header {TOKEN} sent")


def test_every_caller_sends_the_token(with_token, monkeypatch):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, req.headers.get(auth.HEADER)))
        return httpx.Response(200, json={"logged_in": True})

    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient
    monkeypatch.setattr(web.httpx, "AsyncClient", lambda timeout=30: real(transport=transport))
    asyncio.run(web._forward("POST", "/channels/x/message", {"text": "hi"}))
    monkeypatch.setattr(mirror, "_client", httpx.Client(transport=transport))
    mirror._post("x", "alert", {"text": "hi"})
    client = httpx.Client(transport=transport)
    monkeypatch.setattr(httpx, "get", lambda url, headers=None, timeout=None: client.get(url, headers=headers))
    assert inbox.auth_items() == []
    assert seen == [("/channels/x/message", TOKEN), ("/channels/x/alert", TOKEN), ("/auth/claude", TOKEN)]


def test_the_real_service_is_covered(with_token):
    server = pytest.importorskip("agent_team.chat.server")  # needs claude_agent_sdk (chat image)
    c = TestClient(server.app)  # no lifespan: no background loops
    assert c.get("/healthz").status_code == 200
    for path in ("/channels", "/models", "/auth/claude", "/nope"):
        assert c.get(path).status_code == 403
    assert c.get("/channels", headers=auth.headers()).status_code == 200


def test_entrypoint_hides_the_token_from_the_cli_upgrade(tmp_path):
    """Only the uvicorn process gets it, not the npm installs before it."""
    from pathlib import Path
    script = (Path(__file__).resolve().parents[1] / "tools" / "chat-entrypoint.sh").read_text()
    (tmp_path / "cli-upgrade.sh").write_text("bash -c 'echo upgrade=${AT_CHAT_TOKEN-none}'\n")
    (tmp_path / "uvicorn").write_text("#!/bin/bash\necho uvicorn=${AT_CHAT_TOKEN-none}\n")
    (tmp_path / "uvicorn").chmod(0o755)
    script = script.replace("/app", str(tmp_path))
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}"}

    def run(extra: dict) -> list[str]:
        r = subprocess.run(["bash", "-c", script], env={**env, **extra}, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout.split()

    assert run({auth.ENV: TOKEN}) == ["upgrade=none", f"uvicorn={TOKEN}"]
    assert run({}) == ["upgrade=none", "uvicorn=none"]
