import importlib
import json

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from agent_team import guard

HEAD = "a" * 40


def _client(monkeypatch, tmp_path, status=None):
    monkeypatch.setenv("AT_DEPLOY_DIR", str(tmp_path))
    import agent_team.deploy as mod
    mod = importlib.reload(mod)

    async def no_busy():
        return []

    monkeypatch.setattr(mod, "_busy", no_busy)
    if status is not None:
        (tmp_path / "status.json").write_text(json.dumps(status))
    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = request.headers.get("x-user")
        return await call_next(request)

    app.include_router(mod.router)
    return TestClient(app)


def test_disabled_without_env(monkeypatch):
    monkeypatch.delenv("AT_DEPLOY_DIR", raising=False)
    import agent_team.deploy as mod
    mod = importlib.reload(mod)
    app = FastAPI()
    app.include_router(mod.router)
    assert TestClient(app).get("/api/deploy").json() == {"enabled": False}


def test_status_and_request(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path, {"pending": {"head": HEAD, "deployed": "b" * 40, "commits": []}})
    st = c.get("/api/deploy").json()
    assert st["enabled"] and st["pending"]["head"] == HEAD and st["queued"] is None
    r = c.post("/api/deploy", json={"commit": HEAD}, headers={"x-user": "me@example.invalid"})
    assert r.status_code == 200
    req = json.loads((tmp_path / "request.json").read_text())
    assert req["commit"] == HEAD and req["by"] == "me@example.invalid"
    assert req["wait"] is True  # default: let running stages finish
    assert c.get("/api/deploy").json()["queued"]["id"] == req["id"]


def test_request_immediate(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path, {"pending": {"head": HEAD, "deployed": "b" * 40, "commits": []}})
    r = c.post("/api/deploy", json={"commit": HEAD, "wait": False}, headers={"x-user": "me@example.invalid"})
    assert r.status_code == 200
    assert json.loads((tmp_path / "request.json").read_text())["wait"] is False


def test_request_needs_real_user_and_current_head(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path, {"pending": {"head": HEAD}})
    for who in ("internal", "notify"):
        assert c.post("/api/deploy", json={"commit": HEAD}, headers={"x-user": who}).status_code == 403
    assert c.post("/api/deploy", json={"commit": HEAD}).status_code == 403
    assert c.post("/api/deploy", json={"commit": "c" * 40}, headers={"x-user": "me"}).status_code == 409
    assert not (tmp_path / "request.json").exists()


def test_no_second_request_while_running(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path, {"pending": {"head": HEAD}, "job": {"id": "x", "state": "running"}})
    assert c.post("/api/deploy", json={"commit": HEAD}, headers={"x-user": "me"}).status_code == 409


def test_docker_env(monkeypatch):
    monkeypatch.delenv(guard.SOCK_DIR_ENV, raising=False)
    assert guard.docker_env("shop") == {}
    monkeypatch.setenv(guard.SOCK_DIR_ENV, "/run/x/")
    assert guard.docker_env("shop") == {"DOCKER_HOST": "unix:///run/x/shop/docker.sock"}


def test_force_is_the_users_and_only_for_the_running_job(monkeypatch, tmp_path):
    running = {"job": {"id": "j1", "state": "running"}}
    c = _client(monkeypatch, tmp_path, running)
    for who, body, want in (("internal", {"id": "j1", "scope": "chat"}, 403), ("notify", {"id": "j1", "scope": "chat"}, 403),
                            ("me", {"id": "j0", "scope": "chat"}, 409), ("me", {"scope": "workers"}, 409), ("me", {"id": "j1"}, 400)):
        assert c.post("/api/deploy/force", json=body, headers={"x-user": who}).status_code == want
    assert not (tmp_path / "force.json").exists()
    assert c.post("/api/deploy/force", json={"id": "j1", "scope": "chat"}, headers={"x-user": "me"}).status_code == 200
    d = json.loads((tmp_path / "force.json").read_text())
    assert (d["id"], d["scope"]) == ("j1", "chat")
    c = _client(monkeypatch, tmp_path, {"job": {"id": "j1", "state": "done"}})
    assert c.post("/api/deploy/force", json={"id": "j1", "scope": "chat"}, headers={"x-user": "me"}).status_code == 409


def test_stages_get_their_own_socket(monkeypatch):
    monkeypatch.delenv(guard.STAGE_HOST_ENV, raising=False)
    cmd = lambda c: guard._check({"tool_name": "Bash", "tool_input": {"command": c}}, None)  # noqa: E731
    other = "docker -H unix:///run/x/shop/docker.sock ps"
    assert guard.stage_docker_env() == {} and cmd(other) is None
    monkeypatch.setenv(guard.STAGE_HOST_ENV, "unix:///run/x/shop-stages/docker.sock")
    assert guard.stage_docker_env() == {"DOCKER_HOST": "unix:///run/x/shop-stages/docker.sock"}
    for c in (other, "export DOCKER_HOST='unix:///run/x/shop/docker.sock'; docker restart shop-app",
              "curl --unix-socket /run/x/shop/docker.sock http://d/info"):
        assert "Rollout-Stufe" in cmd(c), c
    for c in ("docker ps", 'echo "$DOCKER_HOST"; ls /run/x', "curl --unix-socket /run/x/shop-stages/docker.sock http://d/info",
              "ls -la /var/run/docker.sock"):
        assert cmd(c) is None, c


def test_what_stages_are_told_about_services(monkeypatch):
    from agent_team.worker import pipeline
    monkeypatch.setenv(guard.STAGE_HOST_ENV, "unix:///run/x/shop-stages/docker.sock")
    assert "Only a release stage can change" in pipeline.build_plan_prompt({"id": 1, "title": "x"}, [], [])
    monkeypatch.delenv(guard.STAGE_HOST_ENV)
    assert "Only a release stage can change" not in pipeline.build_plan_prompt({"id": 1, "title": "x"}, [], [])
