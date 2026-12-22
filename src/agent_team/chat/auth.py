"""Shared secret between the web app and the chat service.

Whoever reaches the chat service can give orders to agents, and its container
may share networks with other projects. So every request except
``GET /healthz`` must carry ``AT_CHAT_TOKEN`` in the ``x-at-chat-token``
header. Only the web app (caller) and the chat service (checker) get the
token; ``agent_team.local`` generates one per start.

``token()`` takes the variable out of ``os.environ`` on first use, so agent
processes and tools started later do not inherit it, and registers the value
for log redaction. The start environment stays readable in ``/proc`` for
processes of the same user in the same container.
"""

from __future__ import annotations

import hmac
import json
import logging
import os

from .. import log_redaction

log = logging.getLogger("agent_team.chat")

ENV = "AT_CHAT_TOKEN"
HEADER = "x-at-chat-token"

_token = ""


def token() -> str:
    global _token
    raw = os.environ.pop(ENV, "").strip()
    if raw:
        _token = raw
        log_redaction.register_secret(raw)
    return _token


def headers() -> dict[str, str]:
    """What a caller of the chat service sends along."""
    t = token()
    return {HEADER: t} if t else {}


class RequireToken:
    """Pure ASGI middleware, so it sees WebSockets too. Without a configured
    token everything but ``GET /healthz`` is refused (503)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan" or (
                scope["type"] == "http" and scope["path"] == "/healthz" and scope["method"] == "GET"):
            return await self.app(scope, receive, send)
        want = token()
        sent = next((v for k, v in scope["headers"] if k == HEADER.encode()), b"")
        if want and hmac.compare_digest(sent, want.encode()):
            return await self.app(scope, receive, send)
        if want:
            status, detail = 403, "chat token missing or wrong"
        else:
            status, detail = 503, f"chat service has no {ENV} configured"
        log.warning("refused %s %r: %s", scope.get("method", scope["type"]), scope["path"], detail)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": detail})
            return
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps({"detail": detail}).encode()})
