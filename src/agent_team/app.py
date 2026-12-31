"""agent-team web/API entry point.

Two ways in:

* **Tunnel** (``agent-team`` → this container): every request except
  ``GET /healthz`` must carry a valid Cloudflare Access JWT for the
  ``agent-team`` application; without configuration the app fails closed.
  ``/healthz`` is exempted by the Access app ``agent-team-healthz`` (Bypass)
  so an uptime monitor can reach it — it must stay content-free.
* **Local mode** (``AT_LOCAL=1``, work laptop without Docker, started by
  ``agent_team.local``): no tunnel, no JWT. Two loopback ports: the browser
  port is the user, ``AT_INTERNAL_PORT`` is for workers, scouts and the chat
  agents (same path rules as the internal network). Like the Docker setup's
  network split it stops honest mistakes, not a hostile local process.
* **Internal network** ``agent-team-internal`` (``AT_INTERNAL_NET``): the
  project workers, scouts and the bridge. They call the per-project tasks API
  (``/p/<project>/api/...``) without a JWT. Those containers hold the Docker
  socket anyway, so trusting them adds nothing. Anything from that subnet that
  looks tunnelled (Cloudflare headers) is still treated as tunnel traffic.

A page on another site must not act with the user's login (or reach the local
ports): writes and WebSocket handshakes from a browser need to come from the
app itself (``_foreign_write``, ``_own_origin``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import jwt
from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.requests import HTTPConnection

from contextlib import asynccontextmanager

from . import browser_view, budget, deploy, inbox, projects, push, triggers
from .chat import web as chat_web
from .chat import service as chat_service
from .tasks import autoclose, autorelease, push_requests, retests, service_lock, standstill
from .tasks import db as tasks_db
from .tasks import mirror as task_mirror
from .tasks import router as tasks_router
from .system import router as system_router

log = logging.getLogger("agent_team")
# Own log lines (inbox pushes etc.) at INFO, `ts | LEVEL | msg` like the
# other services; uvicorn keeps its own handlers.
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

ACCESS_TEAM = os.environ.get("AT_ACCESS_TEAM", "").strip()  # e.g. <team>.cloudflareaccess.com
ACCESS_AUD = os.environ.get("AT_ACCESS_AUD", "").strip()    # Application Audience (AUD) tag
_jwks = (
    jwt.PyJWKClient(f"https://{ACCESS_TEAM}/cdn-cgi/access/certs", lifespan=3600)
    if ACCESS_TEAM and ACCESS_AUD
    else None
)

PUBLIC_PATHS = frozenset({"/healthz"})

LOCAL = os.environ.get("AT_LOCAL", "") == "1"
INTERNAL_PORT = int(os.environ.get("AT_INTERNAL_PORT") or 0)

# Subnet of agent-team-internal (workers/bridge/scouts). Empty = no internal
# access at all.
_internal_raw = os.environ.get("AT_INTERNAL_NET", "").strip()
INTERNAL_NET = ipaddress.ip_network(_internal_raw) if _internal_raw else None
INTERNAL_PATH_RE = re.compile(r"^/p/[a-z][a-z0-9-]{1,31}/api/")
# Subnet of agent-team-notify: services that only post alerts (some of them
# internet-facing, e.g. a monitoring app) — notify endpoint only, so they
# cannot touch the tasks API the workers act on.
_notify_raw = os.environ.get("AT_NOTIFY_NET", "").strip()
NOTIFY_NET = ipaddress.ip_network(_notify_raw) if _notify_raw else None
NOTIFY_PATH_RE = re.compile(r"^/p/[a-z][a-z0-9-]{1,31}/api/notify/[a-z][a-z0-9-]{1,47}$")
# ... and programs behind service channels (chat/service.py) send, poll and
# set their command menu; the routes refuse non-service channels.
SERVICE_PATH_RE = re.compile(r"^/p/[a-z][a-z0-9-]{1,31}/api/service/[a-z][a-z0-9-]{1,47}/(send|commands|menu)$")
# Internal callers (workers, services) may also post alerts:
# /p/<project>/api/notify/<channel> — covered by INTERNAL_PATH_RE.


class _QuietWorkerPolls(logging.Filter):
    """Drop uvicorn access lines for successful internal GETs: the workers
    poll /p/<id>/api/tasks?status=… every ~2 s and would bury everything else."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            _client, method, path, _ver, status = args
            if method == "GET" and status == 200 and INTERNAL_PATH_RE.match(str(path)):
                return False
        return True


logging.getLogger("uvicorn.access").addFilter(_QuietWorkerPolls())

STATIC = Path(__file__).parent / "static"
# Built SPA (frontend/ -> vite build), copied in by the Dockerfile.
WEB_DIST = Path(os.environ.get("AT_WEB_DIST", "/app/web"))


def _budget_gate() -> tuple[bool, str]:
    d = budget.decision(for_tasks=True)
    return d.allowed, d.reason


async def _resume_paused(p: projects.Project) -> None:
    with projects.use(p):
        paused = await asyncio.to_thread(tasks_db.budget_paused_tasks)
        # Waits whose time has not come stay parked; try the first one that
        # may go (one start per project/round).
        for cand in paused:
            t = await asyncio.to_thread(tasks_db.resume_budget_paused, cand["id"])
            if t and t.get("status") == "running":
                log.info("resumed %s#%s (%s)", p.id, cand["id"], cand.get("paused_reason"))
                return


async def resume_loop() -> None:
    """Start autopilot stages the budget gate parked, once budget is free —
    one task per project per round so a backlog does not burst."""
    while True:
        try:
            if (await asyncio.to_thread(budget.decision, True)).allowed:
                for p in projects.all_projects():
                    if not p.tasks:
                        continue
                    try:
                        await _resume_paused(p)
                    except Exception as e:  # one project must not hold up the others
                        log.warning("budget resume loop %s: %s", p.id, e)
        except Exception as e:
            log.warning("budget resume loop: %s", e)
        await asyncio.sleep(300)


async def wake_loop() -> None:
    """Resume stages that asked to wait for a time (verdict ``wait``). Own
    loop, every 30 s: the window they wait for can be short."""
    while True:
        for p in projects.all_projects():
            if not p.tasks:
                continue
            try:
                with projects.use(p):
                    for tid in await asyncio.to_thread(tasks_db.wake_waiting):
                        log.info("wait over: resumed %s#%s", p.id, tid)
            except Exception as e:
                log.warning("wake loop %s: %s", p.id, e)
        await asyncio.sleep(30)


async def retest_loop() -> None:
    """Lead autopilot: measure again what the machine cut off (tasks/retests.py)."""
    while True:
        await asyncio.sleep(300)
        for p in projects.all_projects():
            if not p.tasks:
                continue
            try:
                with projects.use(p):
                    await asyncio.to_thread(retests.tick)
            except Exception as e:  # one project must not hold up the others
                log.warning("retest loop %s: %s", p.id, e)


async def release_loop() -> None:
    """Lead autopilot: roll out what passed every check (tasks/autorelease.py),
    and every half hour say what stands still (tasks/standstill.py)."""
    n = 0
    while True:
        await asyncio.sleep(60)
        n += 1
        for p in projects.all_projects():
            if not p.tasks:
                continue
            try:
                with projects.use(p):
                    await asyncio.to_thread(autorelease.tick)
                    await asyncio.to_thread(push_requests.tick)
                    if n % 30 == 10:
                        await asyncio.to_thread(standstill.tick)
            except Exception as e:  # one project must not hold up the others
                log.warning("release loop %s: %s", p.id, e)


async def unlock_loop() -> None:
    """Locked services: open while the stage runs that the user opened them for (tasks/service_lock.py)."""
    while True:
        for p in projects.all_projects():
            if not (p.tasks and p.locked):
                continue
            try:
                with projects.use(p):
                    await asyncio.to_thread(service_lock.tick)
            except Exception as e:  # the file then runs out by itself
                log.warning("unlock loop %s: %s", p.id, e)
        await asyncio.sleep(5)


async def mirror_loop() -> None:
    """Task chats: post pipeline state changes (tasks/mirror.py)."""
    while True:
        try:
            await asyncio.to_thread(task_mirror.tick)
        except Exception as e:
            log.warning("task mirror: %s", e)
        await asyncio.sleep(4)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    tasks_db.budget_gate = _budget_gate
    budget.adopt_config()
    loops = [asyncio.create_task(resume_loop()), asyncio.create_task(wake_loop()), asyncio.create_task(mirror_loop()),
             asyncio.create_task(retest_loop()), asyncio.create_task(release_loop()),
             asyncio.create_task(unlock_loop())]
    if os.environ.get("AT_INBOX_PUSH", "1") == "1":
        loops.append(asyncio.create_task(inbox.notify_loop()))
    yield
    for t in loops:
        t.cancel()


app = FastAPI(title="agent-team", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
if (WEB_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")


def access_identity(request: Request) -> str | None:
    """E-mail from a valid Access JWT (signature, audience, issuer, expiry), else None."""
    token = request.headers.get("cf-access-jwt-assertion")
    if not (_jwks and token):
        return None
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token, key, algorithms=["RS256"], audience=ACCESS_AUD, issuer=f"https://{ACCESS_TEAM}"
        )
    except Exception as e:  # bad token or certs unreachable
        log.warning("Cloudflare Access token rejected: %s", e)
        return None
    return claims.get("email") or claims.get("sub") or "unknown"


def _from_net(request: Request, net) -> bool:
    """Request from ``net`` that did not come through Cloudflare."""
    if net is None or request.client is None:
        return False
    if request.headers.get("cf-ray") or request.headers.get("cf-connecting-ip"):
        return False
    try:
        return ipaddress.ip_address(request.client.host) in net
    except ValueError:
        return False


def _loopback(request: Request) -> bool:
    try:
        return request.client is not None and ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        return False


def _local_port(request: Request) -> int:
    server = request.scope.get("server") or (None, 0)
    return int(server[1] or 0)


def _internal_client(request: Request) -> bool:
    if LOCAL:
        return bool(INTERNAL_PORT) and _local_port(request) == INTERNAL_PORT and _loopback(request)
    return _from_net(request, INTERNAL_NET)


def _notify_client(request: Request) -> bool:
    return _from_net(request, NOTIFY_NET)


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_PORTS = {"http": 80, "https": 443}


def _own_origin(conn: HTTPConnection) -> bool:
    """The browser's Origin names the host this request was sent to. The
    scheme is not compared: TLS ends at the tunnel, the app itself sees http."""
    try:
        origin = urlsplit(conn.headers.get("origin", ""))
        host = urlsplit("//" + conn.headers.get("host", ""))
        port = _PORTS.get(origin.scheme)
        return (port is not None and bool(origin.hostname) and origin.hostname == host.hostname
                and (origin.port or port) == (host.port or port))
    except ValueError:
        return False


def _foreign_write(request: Request, user: bool) -> bool:
    """A write another site's page may have sent. Browsers say where a request
    comes from (Sec-Fetch-Site, older ones only Origin). Without either header
    it is no current browser: fine for workers and alert senders; with the
    user's identity (``user``) only as JSON, which no page can send to another
    site without asking first (CORS preflight, never granted here)."""
    if request.method in SAFE_METHODS:
        return False
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site not in ("same-origin", "none")
    if "origin" in request.headers:
        return not _own_origin(request)
    return user and request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"


def _loopback_host(conn: HTTPConnection) -> bool:
    """Local mode: the Host header names this machine. Any other name is a
    site that points its own domain at 127.0.0.1 (DNS rebinding) and would
    count as same-origin."""
    try:
        name = urlsplit("//" + conn.headers.get("host", "")).hostname or ""
        return name == "localhost" or ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


@app.middleware("http")
async def access_gate(request: Request, call_next):
    # The path the router matches on. request.url is built from the Host
    # header, so a client could make it show any path ("Host: x/healthz?").
    path = request.scope["path"]
    if path in PUBLIC_PATHS and request.method in ("GET", "HEAD"):
        return await call_next(request)
    if LOCAL and not _loopback_host(request):
        return PlainTextResponse("forbidden", status_code=403)
    internal = _internal_client(request)
    notify = not internal and _notify_client(request)
    if _foreign_write(request, user=not (internal or notify)):
        log.warning("refused cross-site %s %r", request.method, path)
        return PlainTextResponse("forbidden: request from another site", status_code=403)
    if internal:
        if not INTERNAL_PATH_RE.match(path):
            return PlainTextResponse("forbidden", status_code=403)
        request.state.user = "internal"
        return await call_next(request)
    if notify:
        if not ((request.method == "POST" and NOTIFY_PATH_RE.match(path)) or SERVICE_PATH_RE.match(path)):
            return PlainTextResponse("forbidden", status_code=403)
        request.state.user = "notify"
        return await call_next(request)
    if LOCAL:
        if not _loopback(request):
            return PlainTextResponse("forbidden", status_code=403)
        request.state.user = "local"
        if request.headers.get("x-at-visible") == "1":
            budget.touch_app_active()
        return await call_next(request)
    if _jwks is None:
        return PlainTextResponse("access not configured", status_code=503)
    who = access_identity(request)
    if who is None:
        return PlainTextResponse("forbidden", status_code=403)
    request.state.user = who
    if request.headers.get("x-at-visible") == "1":   # the user is looking at the app
        budget.touch_app_active()
    return await call_next(request)


@app.get("/healthz")
def healthz() -> PlainTextResponse:
    return PlainTextResponse("ok")


@app.get("/api/me")
def me(request: Request) -> JSONResponse:
    # Signing out is the job of the login in front of the app; without one
    # (local setup) there is nothing to sign out of and no button.
    logout = "/cdn-cgi/access/logout" if _jwks is not None and not LOCAL else None
    return JSONResponse({"user": request.state.user, "logout": logout})


@app.get("/api/version")
def version() -> JSONResponse:
    """Build id of the served frontend (hash of index.html, which names the
    hashed bundle). An open tab compares it with its own and reloads — an old
    bundle silently ignores buttons it doesn't know (user 2026-10-29)."""
    import hashlib
    try:
        build = hashlib.sha1((WEB_DIST / "index.html").read_bytes()).hexdigest()[:12]
    except OSError:
        build = ""
    return JSONResponse({"build": build}, headers={"cache-control": "no-store"})


@app.get("/manifest.webmanifest")
def manifest() -> FileResponse:
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker() -> FileResponse:
    # Served from the root so its scope covers the whole app.
    return FileResponse(STATIC / "sw.js", media_type="text/javascript", headers={"cache-control": "no-cache"})


@app.get("/api/push/key")
def push_key() -> dict:
    return {"key": push.public_key()}


@app.post("/api/push/subscribe")
async def push_subscribe(request: Request) -> dict:
    try:
        n = push.subscribe(await request.json(), request.state.user, request.headers.get("user-agent", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"subscriptions": n}


@app.post("/api/push/test")
async def push_test(request: Request) -> dict:
    delay = min(max(int((await request.json()).get("delay", 0)), 0), 60)

    async def _send() -> list[dict]:
        await asyncio.sleep(delay)
        return await asyncio.to_thread(
            push.send_all, "agent-team", f"Test-Push ({delay} s verzögert) — es funktioniert.", "/"
        )

    if delay:
        asyncio.get_running_loop().create_task(_send())
        return {"scheduled_in_s": delay}
    return {"results": await _send()}


# ---- Per-project tasks API ---------------------------------------------------

async def _project_scope(project: str, request: Request) -> projects.Project:
    """Path dependency: set the current project for this request. Async on
    purpose — a sync dependency runs in a worker thread and its ContextVar
    would not reach the endpoint."""
    try:
        p = projects.get(project)
    except projects.UnknownProject:
        raise HTTPException(404, f"unknown project {project!r}")
    if not p.tasks:
        raise HTTPException(404, f"project {project!r} has no tasks backend")
    projects.set_current(p)
    if getattr(request.state, "user", None) == "internal":
        tasks_router.mark_worker_seen(p.id)
    return p


app.include_router(
    tasks_router.router,
    prefix="/p/{project}/api/tasks",
    dependencies=[Depends(_project_scope)],
)


app.include_router(chat_web.router)
app.include_router(chat_service.router)
app.include_router(deploy.router)
app.include_router(system_router.router)


def _ws_user(ws) -> str | None:
    """The access gate's rules for a WebSocket (HTTP middleware does not see
    them): never internal or notify clients, only pages of the app itself
    (browsers always send Origin here); else the local user or a valid Access
    identity."""
    if _internal_client(ws) or _notify_client(ws) or not _own_origin(ws):
        return None
    if LOCAL and not _loopback_host(ws):
        return None
    if LOCAL:
        return "local" if _loopback(ws) else None
    if _jwks is None:
        return None
    return access_identity(ws)


browser_view.ws_user = _ws_user
app.include_router(browser_view.router)


@app.get("/api/projects")
def list_projects() -> list[dict]:
    return [{"id": p.id, "name": p.name, "worker": p.worker, "tasks": p.tasks,
             "channels": [{"id": c.id, "label": c.label} for c in p.channels]}
            for p in projects.all_projects()]


def _autopilot_project(project: str) -> projects.Project:
    try:
        p = projects.get(project)
    except projects.UnknownProject:
        raise HTTPException(404, f"unknown project {project!r}")
    if not p.tasks:
        raise HTTPException(404, f"project {project!r} has no tasks backend")
    return p


# Outside /p/<project>/api/ on purpose: agents do not reach the switch.
@app.get("/api/lead-autopilot/{project}")
def lead_autopilot(project: str) -> dict:
    with projects.use(_autopilot_project(project)):
        return autoclose.status()


@app.post("/api/lead-autopilot/{project}")
async def set_lead_autopilot(project: str, request: Request) -> dict:
    p = _autopilot_project(project)
    body = await request.json()
    key = next((k for k in ("on", "start", "release") if isinstance(body, dict) and isinstance(body.get(k), bool)), None)
    if key is None or len(body) != 1:
        raise HTTPException(400, "body must be {on: true|false}, {start: true|false} or {release: true|false}")
    with projects.use(p):
        if key == "on":
            autoclose.set_on(body["on"])
        elif key == "start" and not autoclose.set_start(body["start"]):
            raise HTTPException(409, "Erst den Autopiloten einschalten")
        elif key == "release" and not autoclose.set_release(body["release"]):
            raise HTTPException(409, "Erst den Autopiloten einschalten" if autorelease.available()
                                else "In diesem Projekt bleibt das Ausrollen immer bei dir")
        return await asyncio.to_thread(autoclose.status)


@app.get("/api/budget")
def get_budget() -> dict:
    return {**budget.summary(), "history": budget.samples()}


@app.post("/api/budget/config")
async def set_budget_config(request: Request) -> dict:
    body = await request.json()
    cfg = budget.Config.load()
    for k, v in (body or {}).items():
        if k in budget.Config.__dataclass_fields__:
            setattr(cfg, k, type(getattr(cfg, k))(v))
    cfg.save()
    return budget.summary()


@app.post("/api/budget/probe")
async def budget_probe() -> dict:
    """Measure now (one tiny haiku call in agent-team-chat)."""
    await chat_web._forward("POST", "/budget/probe")
    return budget.summary()


def _team_scouts(project: str) -> list[dict]:
    import yaml
    try:
        p = projects.get(project)
    except projects.UnknownProject:
        raise HTTPException(404, f"unknown project {project!r}")
    try:
        team = yaml.safe_load((p.team_dir / "team.yaml").read_text()) or {}
    except (OSError, ValueError):
        return []
    return [s for s in team.get("scouts") or [] if s.get("id")]


SCOUT_RUN_MAX_S = 4 * 3600   # a "running" mark older than this was left by a dead worker


def _scout_running(state: dict) -> bool:
    try:
        since = float(state.get("running_since") or 0)
    except (TypeError, ValueError):
        return False
    return 0 < time.time() - since < SCOUT_RUN_MAX_S


@app.get("/p/{project}/api/scouts")
def list_scouts(project: str) -> list[dict]:
    """The project's scheduled runs (scouts, lead, weekly report) and their state."""
    control = projects.get(project).control_dir / "scouts"
    requested = triggers.web_dir(projects.get(project)) / "scouts"
    out = []
    for s in _team_scouts(project):
        sid = str(s["id"])
        try:
            state = json.loads((control / f"{sid}.json").read_text())
        except (OSError, ValueError):
            state = {}
        out.append({"id": sid, "role": s.get("role"), "lead": bool(s.get("lead")), "report": bool(s.get("report")),
                    "channel": s.get("channel"),
                    "every_hours": s.get("every_hours"), "last_run": state.get("last_run"),
                    "last_error": state.get("last_error"), "requested": (requested / f"{sid}.run").exists(),
                    "running": _scout_running(state)})
    return out


@app.post("/p/{project}/api/scouts/{sid}/run")
def run_scout_now(project: str, sid: str, request: Request) -> dict:
    """"Jetzt laufen lassen": the project's worker starts the run on its next
    tick, regardless of schedule and pacer (a manual pause still holds it)."""
    if getattr(request.state, "user", None) in ("internal", "notify"):
        raise HTTPException(403, "only from the app")
    if sid not in {str(s["id"]) for s in _team_scouts(project)}:
        raise HTTPException(404, f"no scheduled run {sid!r} in {project}")
    triggers.request(triggers.web_dir(projects.get(project)) / "scouts" / f"{sid}.run")
    return {"requested": True}


class TriggerTaken(BaseModel):
    stamp: str


@app.post("/p/{project}/api/scouts/{sid}/run/taken")
def scout_run_taken(project: str, sid: str, body: TriggerTaken) -> dict:
    """The worker picked the "Jetzt laufen lassen" tap up (triggers.py):
    remove the trigger with this stamp — nothing else."""
    if sid not in {str(s["id"]) for s in _team_scouts(project)}:
        raise HTTPException(404, f"no scheduled run {sid!r} in {project}")
    if not triggers.confirm_taken(triggers.web_dir(projects.get(project)) / "scouts" / f"{sid}.run", body.stamp):
        raise HTTPException(409, "kein Auftrag mit dieser Kennung")
    return {"taken": True}


def _watchdog_channels(project: str) -> list[projects.Channel]:
    try:
        p = projects.get(project)
    except projects.UnknownProject:
        raise HTTPException(404, f"unknown project {project!r}")
    return [c for c in p.channels if c.id.endswith("-watchdog")]


@app.get("/p/{project}/api/watchdog")
def watchdog_alerts(project: str, limit: int = 150) -> list[dict]:
    """The project's visible (not deleted) watchdog alerts, newest last —
    for the lead run, which proposes a fix or deleting them."""
    from .chat import log as chatlog
    checks = {c.check_of or "" for c in projects.check_channels()}
    out = []
    for ch in _watchdog_channels(project):
        for ev in chatlog.iter_tail(ch.id, max_bytes=5_000_000):
            if ev.get("type") != "alert":
                continue
            out.append({"channel": ch.id, "seq": ev["seq"], "ts": ev.get("ts"), "source": ev.get("source"),
                        "title": ev.get("title"), "text": str(ev.get("text") or "")[:600],
                        "checked": f"{ch.id}:{ev['seq']}" in checks})
    out.sort(key=lambda e: e.get("ts") or "")
    return out[-max(1, min(limit, 500)):]


@app.post("/p/{project}/api/watchdog/dismiss/{key}")
def watchdog_dismiss(project: str, key: str, request: Request) -> dict:
    """The user's tap on the lead's "Watchdog-Meldungen löschen" card: hides
    the alerts the lead listed (stored by the worker under
    <control>/watchdog/<key>.json). Agents cannot delete alerts."""
    from .chat import log as chatlog
    if getattr(request.state, "user", None) in ("internal", "notify"):
        raise HTTPException(403, "only from the app")
    if not re.fullmatch(r"[a-z0-9-]{1,40}", key):
        raise HTTPException(400, "bad key")
    f = projects.get(project).control_dir / "watchdog" / f"{key}.json"
    try:
        spec = json.loads(f.read_text())
    except (OSError, ValueError):
        raise HTTPException(404, "no such proposal")
    allowed = {c.id for c in _watchdog_channels(project)}
    deleted = already = 0
    for ch, seqs in (spec.get("alerts") or {}).items():
        if ch in allowed:
            alerts = {e["seq"] for e in chatlog.iter_tail(ch, max_bytes=5_000_000) if e.get("type") == "alert"}
            gone = chatlog.deleted_seqs(ch)
            deleted += len(chatlog.delete(ch, [int(x) for x in seqs if int(x) in alerts]))
            already += sum(1 for x in seqs if int(x) in gone)   # removed by hand before the tap
    spec["done"] = time.time()
    f.write_text(json.dumps(spec, ensure_ascii=False))
    return {"deleted": deleted, "already": already}


@app.get("/p/{project}/api/budget")
def project_budget(project: str) -> dict:
    """For autonomous jobs on the internal network (scouts): may I run?"""
    return budget.decision().as_dict()


@app.post("/p/{project}/api/budget/sample")
async def project_budget_sample(project: str, request: Request) -> dict:
    """A worker run's rate_limit_info (worker/usage.py) — keeps the usage
    display current while only tasks and scouts work."""
    body = await request.json()
    info = (body or {}).get("info")
    src = re.sub(r"[^a-z0-9:_-]", "", str((body or {}).get("source") or "worker").lower())[:40]
    sample = budget.record(info if isinstance(info, dict) else {}, f"{project}:{src}")
    return {"recorded": sample is not None}


@app.get("/api/inbox")
def get_inbox() -> list[dict]:
    return inbox.all_items()


@app.get("/api/inbox/channels")
def inbox_channels() -> list[dict]:
    """Chat channels that can send to the inbox, with their mode."""
    modes = inbox.channel_modes()
    out = []
    for p in projects.all_projects():
        for ch in list(p.channels) + [c for c in projects.custom_channels() if c.project == p.id]:
            out.append({"id": ch.id, "label": ch.label, "project": p.id, "project_name": p.name,
                        "mode": modes.get(ch.id, "important")})
    return out


class InboxMode(BaseModel):
    mode: str


@app.post("/api/inbox/channels/{channel}")
def set_inbox_channel(channel: str, body: InboxMode, request: Request) -> dict:
    if getattr(request.state, "user", None) in ("internal", "notify"):
        raise HTTPException(403, "nur in der App")
    try:
        projects.get_channel(channel)
        inbox.set_channel_mode(channel, body.mode)
    except projects.UnknownProject:
        raise HTTPException(404, f"unbekannter Kanal {channel!r}")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"id": channel, "mode": body.mode}


# ---- SPA ---------------------------------------------------------------------
# Registered last: every other GET that is not an API path renders the app
# (client-side routes like /inbox, /p/<id>/tasks).

@app.get("/{path:path}", include_in_schema=False)
def spa(path: str) -> FileResponse:
    if path.startswith("api/") or INTERNAL_PATH_RE.match("/" + path):
        raise HTTPException(404)
    index = WEB_DIST / "index.html"
    if not index.exists():
        raise HTTPException(503, "frontend not built")
    return FileResponse(index, headers={"cache-control": "no-cache"})
