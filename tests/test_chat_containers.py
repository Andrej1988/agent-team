"""Pausing a chat's own containers: only owned ones in the agent slice,
per-container errors are skipped, resume finds containers by labels."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_team.chat import containers
from agent_team.system.owned import Owner

SLICE = "agent-tasks.slice"
OWNER = Owner("demo", "demo-research", None)


def _box(cid, chat, state="running", cgroup=SLICE, project="demo", compose=()):
    return {"Id": cid, "Name": f"/{cid}",
            "State": {"Status": state},
            "Config": {"Labels": {"at.project": project, "at.chat": chat,
                                  **{f"com.docker.compose.{k}": v for k, v in dict(compose).items()}}},
            "HostConfig": {"CgroupParent": cgroup}}


class FakeDocker:
    def __init__(self, boxes, broken=()):
        self.boxes = {b["Id"]: b for b in boxes}
        self.broken = set(broken)
        self.calls: list[list[str]] = []
        self.envs: list[dict] = []

    def __call__(self, cmd, capture_output=True, text=True, env=None, timeout=None, **kw):
        self.calls.append(cmd)
        self.envs.append(env or {})
        sub = cmd[1]
        if sub == "ps":
            out = "\n".join(json.dumps({"ID": c, "Names": c, "State": b["State"]["Status"],
                                        "Labels": "at.project=demo"})
                            for c, b in self.boxes.items())
            return SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")
        if sub == "inspect":
            if cmd[-1] in self.broken:
                return SimpleNamespace(returncode=1, stdout="[]", stderr="Error: No such object")
            return SimpleNamespace(returncode=0, stdout=json.dumps([self.boxes[cmd[-1]]]), stderr="")
        if sub in ("pause", "unpause"):
            self.boxes[cmd[-1]]["State"]["Status"] = "paused" if sub == "pause" else "running"
            return SimpleNamespace(returncode=0, stdout=cmd[-1], stderr="")
        raise AssertionError(cmd)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("AT_DOCKER_LIMITS", json.dumps({"max_memory": "16g", "cgroup_parent": SLICE}))
    monkeypatch.setenv("AT_DOCKER_SOCK_DIR", "/run/at-docker")
    monkeypatch.setenv("AT_DOCKER_LABELS", "at.project=other,at.chat=x")


def _acted(fake, verb):
    return [c[-1] for c in fake.calls if c[1] == verb]


def test_pause_only_owned_in_slice():
    fake = FakeDocker([_box("mine", "demo-research"),
                       _box("noslice", "demo-research", cgroup=""),
                       _box("other", "demo-other")])
    res = containers.pause(OWNER, True, run=fake)
    assert res["done"] == ["mine"]
    assert [s["name"] for s in res["skipped"]] == ["noslice"]
    assert _acted(fake, "pause") == ["mine"]
    ps = fake.calls[0]
    assert ps[:3] == ["docker", "ps", "-a"] and "label=at.project=demo" in ps
    for e in fake.envs:
        assert e["DOCKER_HOST"] == "unix:///run/at-docker/demo/docker.sock"
        assert "AT_DOCKER_LABELS" not in e


def test_pause_takes_a_run_from_a_services_image_but_no_service():
    of_image = {"project": "demo-stack", "service": "web"}
    fake = FakeDocker([_box("run", "demo-research", compose=of_image),
                       _box("web", "demo-research", compose={**of_image, "oneoff": "False"}),
                       _box("bot-1", "demo-research", compose={**of_image, "oneoff": "True"})])
    assert containers.pause(OWNER, True, run=fake) == {"done": ["run"], "skipped": []}
    assert _acted(fake, "pause") == ["run"]


def test_foreign_project_labels_not_touched():
    fake = FakeDocker([_box("spoof", "demo-research", project="elsewhere")])
    res = containers.pause(OWNER, True, run=fake)
    assert res == {"done": [], "skipped": []}
    assert not _acted(fake, "pause")


def test_pause_missing_container_skipped():
    fake = FakeDocker([_box("gone", "demo-research"), _box("mine", "demo-research")], broken={"gone"})
    res = containers.pause(OWNER, True, run=fake)
    assert res["done"] == ["mine"]
    assert res["skipped"][0]["name"] == "gone" and res["skipped"][0]["reason"]


def test_resume_finds_by_labels():
    fake = FakeDocker([_box("mine", "demo-research", state="paused"),
                       _box("busy", "demo-research", state="running")])
    res = containers.pause(OWNER, False, run=fake)
    assert res["done"] == ["mine"]
    assert _acted(fake, "unpause") == ["mine"]


def test_no_slice_configured_pauses_nothing(monkeypatch):
    monkeypatch.delenv("AT_DOCKER_LIMITS")
    fake = FakeDocker([_box("mine", "demo-research")])
    res = containers.pause(OWNER, True, run=fake)
    assert res["done"] == [] and res["skipped"] == [{"name": "mine", "reason": "kein Slice konfiguriert"}]
    assert not _acted(fake, "pause")


def test_docker_failure_is_no_exception():
    def boom(*a, **kw):
        raise OSError("no docker")
    res = containers.pause(OWNER, True, run=boom)
    assert res["done"] == [] and res["skipped"][0]["reason"]


def test_endpoint_pause_and_resume(tmp_path, monkeypatch):
    server = pytest.importorskip("agent_team.chat.server")  # needs claude_agent_sdk (chat image)
    from fastapi.testclient import TestClient
    from agent_team import projects
    from agent_team.chat import runtime

    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-research", project="demo", label="Research", cwd="/tmp")
    monkeypatch.setitem(server.runtimes, ch.id, runtime.ChannelRuntime(ch, None))
    monkeypatch.setattr(containers, "pause", lambda owner, on, run=None: {
        "done": ["mine"], "skipped": [{"name": "x", "reason": "nicht im Agenten-Slice"}]})
    monkeypatch.setattr(server.auth, "_token", "test-token-123456")
    client = TestClient(server.app, headers=server.auth.headers())  # no lifespan: no background loops
    r = client.post("/channels/demo-research/containers/pause").json()
    assert r["done"] == ["mine"] and r["skipped"][0]["name"] == "x" and r["paused"]["at"]
    r = client.post("/channels/demo-research/containers/resume").json()
    assert r["paused"] is None
    assert client.post("/channels/demo-research/containers/kill").status_code == 404
