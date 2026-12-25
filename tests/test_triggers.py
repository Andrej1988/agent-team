"""The user's trigger files (triggers.py): "Übernehmen" and "Jetzt laufen
lassen" go to a folder of their own when AT_TRIGGER_DIR is set — the worker
only reads it and reports a trigger taken; without the variable they stay in
the control dir."""

from __future__ import annotations

import importlib
import json

import pytest
from fastapi.testclient import TestClient

from agent_team import projects, triggers


@pytest.fixture()
def api(monkeypatch):
    """(user, agent): the browser behind the tunnel, a caller on the internal net."""
    monkeypatch.setenv("AT_ACCESS_TEAM", "example.cloudflareaccess.com")
    monkeypatch.setenv("AT_ACCESS_AUD", "aud")
    import agent_team.app as mod
    mod = importlib.reload(mod)
    monkeypatch.setattr(mod, "_internal_client", lambda r: r.headers.get("x-test-internal") == "1")
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    user = TestClient(mod.app, headers={"sec-fetch-site": "same-origin"})
    agent = TestClient(mod.app, headers={"x-test-internal": "1"})
    return user, agent


def _task_with_branch(user, demo_project) -> int:
    tid = user.post("/p/demo/api/tasks", json={"title": "Idee", "repos": ["demo-swing"]}).json()["id"]
    d = demo_project.control_dir / "worktrees"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{tid}.json").write_text(json.dumps({"branch": f"task/{tid}", "pending": True, "repos": {}}))
    return tid


def test_without_the_variable_triggers_stay_in_the_control_dir(api, demo_project, monkeypatch):
    monkeypatch.setattr(triggers, "WEB_ROOT", None)
    user, _ = api
    tid = _task_with_branch(user, demo_project)
    assert user.post(f"/p/demo/api/tasks/{tid}/apply").json() == {"requested": True}
    assert (demo_project.control_dir / "worktrees" / f"{tid}.apply").exists()
    assert user.post("/p/demo/api/scouts/lead/run").json() == {"requested": True}
    assert (demo_project.control_dir / "scouts" / "lead.run").exists()


def test_apply_goes_to_the_trigger_folder_and_is_removed_by_stamp(api, demo_project, tmp_path, monkeypatch):
    root = tmp_path / "triggers"
    monkeypatch.setattr(triggers, "WEB_ROOT", root)
    user, agent = api
    tid = _task_with_branch(user, demo_project)
    assert agent.post(f"/p/demo/api/tasks/{tid}/apply").status_code == 403   # still the user's tap only
    assert user.post(f"/p/demo/api/tasks/{tid}/apply").json() == {"requested": True}
    f = root / "demo" / "worktrees" / f"{tid}.apply"
    assert f.exists()
    assert not (demo_project.control_dir / "worktrees" / f"{tid}.apply").exists()
    stamp = f.read_text()
    # the worker's report: only the trigger with this stamp, of this task
    assert agent.post(f"/p/demo/api/tasks/{tid}/apply/taken", json={"stamp": "other"}).status_code == 409
    assert agent.post(f"/p/demo/api/tasks/{tid + 1}/apply/taken", json={"stamp": stamp}).status_code == 409
    assert f.exists()
    assert agent.post(f"/p/demo/api/tasks/{tid}/apply/taken", json={"stamp": stamp}).json() == {"taken": True}
    assert not f.exists()
    assert agent.post(f"/p/demo/api/tasks/{tid}/apply/taken", json={"stamp": stamp}).status_code == 409  # once


def test_scout_run_goes_to_the_trigger_folder(api, demo_project, tmp_path, monkeypatch):
    root = tmp_path / "triggers"
    monkeypatch.setattr(triggers, "WEB_ROOT", root)
    user, agent = api

    def requested():
        return {s["id"]: s["requested"] for s in user.get("/p/demo/api/scouts").json()}["lead"]

    assert agent.post("/p/demo/api/scouts/lead/run").status_code == 403
    # a file an agent put at the old place is not a request
    (demo_project.control_dir / "scouts").mkdir(parents=True, exist_ok=True)
    (demo_project.control_dir / "scouts" / "lead.run").write_text("1")
    assert requested() is False
    assert user.post("/p/demo/api/scouts/lead/run").json() == {"requested": True}
    f = root / "demo" / "scouts" / "lead.run"
    assert f.exists() and requested() is True
    assert agent.post("/p/demo/api/scouts/lead/run/taken", json={"stamp": "other"}).status_code == 409
    assert agent.post("/p/demo/api/scouts/nope/run/taken", json={"stamp": f.read_text()}).status_code == 404
    assert agent.post("/p/demo/api/scouts/lead/run/taken", json={"stamp": f.read_text()}).json() == {"taken": True}
    assert not f.exists() and requested() is False
    # the worker marks the run while it runs; an old mark is a dead worker's
    import json as _json
    import time as _time
    state = demo_project.control_dir / "scouts" / "lead.json"
    running = lambda: {s["id"]: s["running"] for s in user.get("/p/demo/api/scouts").json()}["lead"]  # noqa: E731
    state.write_text(_json.dumps({"running_since": _time.time() - 30}))
    assert running() is True
    state.write_text(_json.dumps({"running_since": _time.time() - 5 * 3600}))
    assert running() is False


def test_a_newer_click_survives_the_report_of_the_older_one(tmp_path, monkeypatch):
    f = tmp_path / "worktrees" / "7.apply"
    triggers.request(f)
    old = f.read_text()
    f.write_text("newer")                       # the user tapped again meanwhile
    logged = []
    monkeypatch.setattr(triggers.log, "info", lambda msg, *a: logged.append(msg % a))
    assert triggers.confirm_taken(f, old) is False
    assert f.read_text() == "newer" and not logged
    assert triggers.confirm_taken(f, "newer") is True
    # any internal caller may report a click taken: the removal leaves a trace
    assert logged == [f"trigger {f} taken (click 'newer')"]
    assert triggers.confirm_taken(f, "newer") is False


def test_web_dir_is_per_project(tmp_path, monkeypatch, demo_project):
    monkeypatch.setattr(triggers, "WEB_ROOT", tmp_path / "t")
    assert triggers.web_dir(demo_project) == tmp_path / "t" / "demo"
    monkeypatch.setattr(triggers, "WEB_ROOT", None)
    assert triggers.web_dir(demo_project) == demo_project.control_dir
    assert projects.get("demo").control_dir == demo_project.control_dir
