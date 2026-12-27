"""Deploy button: the user redeploys agent-team itself from the web app.

Agents get Docker only through a restricted socket proxy, so they cannot
redeploy their own services (a changed compose file could hand them the raw
socket back). Instead a host-side deployer (not part of this repo) watches a
queue directory that only this web app mounts:

* ``status.json`` (written by the deployer): deployed commit, the branch head,
  commits in between, the last job with its log.
* ``force.json`` (written here on a click): ``{id, scope, by, ts}`` — the running
  job ``id`` stops waiting: ``chat`` = for chat answers, ``workers`` = for work in the projects.
* ``request.json`` (written here on a click): ``{id, by, commit, ts, wait}`` —
  the deployer builds exactly that commit, the one the user saw; ``wait``
  (default) lets running stages finish first, ``false`` restarts at once.

Env ``AT_DEPLOY_DIR`` enables it (unset = the settings page hides the section).
Requests need a real user (Access login or local mode), never the internal or
notify networks.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request



router = APIRouter()
_DIR = os.environ.get("AT_DEPLOY_DIR", "").strip()
DEPLOY_DIR: Optional[Path] = Path(_DIR) if _DIR else None
NOT_A_USER = {"internal", "notify"}


def _read(name: str) -> dict:
    if DEPLOY_DIR is None:
        return {}
    try:
        return json.loads((DEPLOY_DIR / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


async def _busy() -> list[dict]:
    """Chats with a running turn and tasks whose worker is busy — a deploy
    restarts them; the deployer lets running stages finish first (drain)."""
    from .chat import web as chat_web
    out: list[dict] = []
    try:
        for c in await chat_web.channels():
            live = c.get("live") or {}
            if live.get("busy") or live.get("bg_detached"):
                out.append({"kind": "chat", "id": c["id"], "label": c.get("label") or c["id"], "project": c["project"]})
            elif (c.get("task") or {}).get("working"):
                out.append({"kind": "task", "id": c["id"], "label": c.get("label") or c["id"], "project": c["project"]})
    except Exception as e:  # chat service down: no info, not an error
        out.append({"kind": "unknown", "id": "-", "label": f"Chat-Dienst nicht erreichbar ({e})", "project": ""})
    return out


@router.get("/api/deploy")
async def deploy_status() -> dict:
    if DEPLOY_DIR is None:
        return {"enabled": False}
    st = _read("status.json")
    req = _read("request.json")
    job = st.get("job") or {}
    queued = bool(req.get("id")) and req.get("id") != job.get("id")
    return {
        "enabled": True,
        "pending": st.get("pending"),
        "job": job or None,
        "queued": req if queued else None,
        "updated": st.get("updated"),
        "error": st.get("error"),
        "services": st.get("services") or [],
        "busy": await _busy(),
    }


@router.post("/api/deploy")
async def deploy_request(request: Request) -> dict:
    if DEPLOY_DIR is None:
        raise HTTPException(404, "deploy not configured")
    user = getattr(request.state, "user", None)
    if not user or user in NOT_A_USER:
        raise HTTPException(403, "only the user can deploy")
    body = await request.json()
    commit = str(body.get("commit") or "")
    st = _read("status.json")
    head = (st.get("pending") or {}).get("head")
    if not head or commit != head:
        raise HTTPException(409, "Stand hat sich geändert — Seite neu laden")
    if (st.get("job") or {}).get("state") == "running":
        raise HTTPException(409, "Ein Deploy läuft schon")
    # wait (default): the deployer lets running stages finish first (drain);
    # False = restart right away, cutting off running stages and chat answers.
    req = {"id": uuid.uuid4().hex, "by": user, "commit": commit, "ts": time.time(),
           "wait": body.get("wait", True) is not False}
    tmp = DEPLOY_DIR / "request.json.tmp"
    tmp.write_text(json.dumps(req), encoding="utf-8")
    os.replace(tmp, DEPLOY_DIR / "request.json")
    return {"queued": req}


@router.post("/api/deploy/force")
async def deploy_force(request: Request) -> dict:
    """Stop waiting for running work. The user's click only: it is the one way
    a release stage or an "Übernehmen" gets cut off."""
    if DEPLOY_DIR is None:
        raise HTTPException(404, "deploy not configured")
    user = getattr(request.state, "user", None)
    if not user or user in NOT_A_USER:
        raise HTTPException(403, "only the user can deploy")
    body = await request.json()
    job = _read("status.json").get("job") or {}
    scope = body.get("scope")
    if scope not in ("chat", "workers"):
        raise HTTPException(400, "scope: chat | workers")
    if job.get("state") != "running" or not job.get("id") or body.get("id") != job["id"]:
        raise HTTPException(409, "Dieser Deploy läuft nicht mehr — Seite neu laden")
    tmp = DEPLOY_DIR / "force.json.tmp"
    tmp.write_text(json.dumps({"id": job["id"], "scope": scope, "by": user, "ts": time.time()}), encoding="utf-8")
    os.replace(tmp, DEPLOY_DIR / "force.json")
    return {"forced": job["id"]}



