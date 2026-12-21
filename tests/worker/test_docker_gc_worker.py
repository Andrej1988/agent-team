"""Worker side of the Docker cleanup: task status, unmerged work, unreadable state."""

from __future__ import annotations

import pytest

pytest.importorskip("claude_agent_sdk")  # chat/worker image only
from agent_team.worker import docker_gc as gc  # noqa: E402
from agent_team.worker import worker  # noqa: E402

P = worker.PROJECT_ID


def _inv():
    labels = {gc.L_PROJECT: P, gc.L_TASK: "7", gc.L_STAGE: "dev"}
    return gc.Inventory([gc.Container("c7", "task-7-db", "exited", "sha256:i", labels, [], [], [])])


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(worker.monitor_control, "CONTROL_DIR", tmp_path)
    monkeypatch.setattr(worker, "WS", None)
    monkeypatch.setattr(worker, "GC", gc.Config(mode="on", channel=""))
    monkeypatch.setattr(gc, "inventory", lambda run=None: _inv())
    monkeypatch.setattr(worker, "_gc_roots", lambda: [])
    calls, notes = [], []
    monkeypatch.setattr(gc, "_run", lambda cmd: calls.append(cmd) or __import__("subprocess").CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(worker, "_notify_task", lambda tid, title, text, buttons=None: notes.append((tid, text)))
    return calls, notes, tmp_path


def _status(monkeypatch, value):
    def get(tid):
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(worker.tasks_api, "get_task", get)


def test_done_task_is_cleaned_quietly(env, monkeypatch):
    calls, notes, tmp = env
    _status(monkeypatch, {"id": 7, "status": "done"})
    worker._gc_run({7}, daily=False)
    assert calls == [["docker", "rm", "-v", "c7"]]
    assert notes == []                      # gc.log only
    assert "| INFO | entfernt: container c7" in (tmp / "docker-gc" / "gc.log").read_text()


@pytest.mark.parametrize("status", [{"id": 7, "status": "in_progress"}, {"id": 7, "status": "new"},
                                    None, {"id": 7}, RuntimeError("api down")])
def test_open_missing_or_unreadable_status_removes_nothing(env, monkeypatch, status):
    calls, notes, _ = env
    _status(monkeypatch, status)
    worker._gc_run({7}, daily=False)
    assert calls == [] and notes == []


def test_unmerged_branch_keeps_the_task(env, monkeypatch, tmp_path):
    calls, _, _ = env
    _status(monkeypatch, {"id": 7, "status": "done"})
    monkeypatch.setattr(worker, "WS", worker.workspace.Layout(tmp_path, tmp_path / "wt"))
    monkeypatch.setattr(worker.workspace, "worktrees", lambda lay, tid: [("", tmp_path)])
    monkeypatch.setattr(worker.workspace, "state", lambda lay, tid: {"pending": True, "repos": {".": {"ahead": 2}}})
    worker._gc_run({7}, daily=False)
    assert calls == []
    monkeypatch.setattr(worker.workspace, "state", lambda lay, tid: {"pending": False, "repos": {".": {"dirty": True}}})
    worker._gc_run({7}, daily=False)
    assert calls == []


def test_dry_run_mode_removes_nothing(env, monkeypatch):
    calls, notes, tmp = env
    monkeypatch.setattr(worker, "GC", gc.Config(mode="dry-run"))
    _status(monkeypatch, {"id": 7, "status": "closed"})
    worker._gc_run({7}, daily=False)
    assert calls == [] and notes == []
    assert "| DRY |" in (tmp / "docker-gc" / "gc.log").read_text()


def test_broken_register_removes_nothing(env, monkeypatch):
    calls, _, tmp = env
    (tmp / "docker-gc").mkdir()
    (tmp / "docker-gc" / "rollback.jsonl").write_text("{not json\n")
    _status(monkeypatch, {"id": 7, "status": "done"})
    worker._gc_run({7}, daily=False)
    assert calls == []
    assert "nichts entfernt" in (tmp / "docker-gc" / "gc.log").read_text()


def test_daily_run_finds_tasks_by_label(env, monkeypatch):
    calls, _, _ = env
    _status(monkeypatch, {"id": 7, "status": "done"})
    monkeypatch.setattr(gc, "disk_warning", lambda *a, **k: None)
    worker._gc_run(set(), daily=True)
    assert ["docker", "rm", "-v", "c7"] in calls


def test_stage_labels_reach_the_agent_env():
    assert gc.label_env(P, 3, "dev")[gc.LABELS_ENV].startswith(f"at.project={P},at.task=3,")


def test_daily_containers_live_images_dry_run_and_only_the_disk_speaks(env, monkeypatch):
    calls, notes, tmp = env
    old = gc.Image("sha256:old", ["shop:pre-task7"], 5, {gc.L_PROJECT: P})
    monkeypatch.setattr(gc, "inventory", lambda run=None: gc.Inventory(_inv().containers, [old]))
    monkeypatch.setattr(gc, "load_usage", lambda p: {"since": "2020-01-01T00:00:00+00:00", "images": {}})
    monkeypatch.setattr(worker, "GC", gc.Config(channel="ops"))
    said = []
    monkeypatch.setattr(worker.scouts, "_notify", lambda *a: said.append(a[2]))
    _status(monkeypatch, {"id": 7, "status": "done"})
    monkeypatch.setattr(gc, "disk_warning", lambda *a, **k: None)
    worker._gc_run(set(), daily=True)
    assert calls == [["docker", "rm", "-v", "c7"]] and said == [] and notes == []
    assert "| DRY | würde entfernen: image old" in (tmp / "docker-gc" / "gc.log").read_text()
    monkeypatch.setattr(gc, "disk_warning", lambda *a, **k: ("Platte voll", "x"))
    worker._gc_run(set(), daily=True)
    assert said == ["Platte voll"]
