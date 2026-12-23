"""Worker side of the user's trigger files (triggers.py): from the control
dir without TASKS_TRIGGER_DIR; with it only from the read-only folder, taken
through the API before anything starts — never twice, never from the old place."""

import asyncio
import os
import stat
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "base"))

from agent_team import triggers  # noqa: E402
from agent_team.worker import scouts, worker, workspace  # noqa: E402


@pytest.fixture()
def applied(tmp_path, monkeypatch):
    """Control dir + a recorder instead of the real "Übernehmen" run."""
    control = tmp_path / "control"
    (control / "worktrees").mkdir(parents=True)
    monkeypatch.setattr(worker, "WS", workspace.Layout(tmp_path / "main", tmp_path / "wt", control))
    monkeypatch.setattr(worker, "_ws_sweep_last", float("inf"))    # no sweep in these tests
    monkeypatch.setattr(worker, "_applying", set())
    monkeypatch.setattr(worker, "_in_flight_stage_tasks", set())
    started, threads = [], []

    def handle(tid):
        started.append(tid)
        worker._applying.discard(tid)

    real_thread = threading.Thread

    def thread(*a, **kw):
        t = real_thread(*a, **kw)
        threads.append(t)
        return t

    monkeypatch.setattr(worker, "_handle_apply", handle)
    monkeypatch.setattr(worker.threading, "Thread", thread)

    def tick():
        worker._workspace_tick()
        for t in threads:
            t.join(5)
        return list(started)
    return control, tick


def _read_only(folder: Path):
    for p in [*folder.rglob("*"), folder]:
        os.chmod(p, stat.S_IMODE(p.stat().st_mode) & ~0o222)


def test_without_the_variable_the_control_dir_triggers(applied, monkeypatch):
    control, tick = applied
    monkeypatch.setattr(triggers, "WORKER_DIR", None)
    monkeypatch.setattr(worker.tasks_api, "apply_taken", lambda *a: pytest.fail("no API report in the old mode"))
    (control / "worktrees" / "7.apply").write_text("1.0")
    assert tick() == [7]
    assert not (control / "worktrees" / "7.apply").exists()
    assert tick() == [7]


def test_trigger_folder_is_taken_through_the_api_once(applied, tmp_path, monkeypatch):
    control, tick = applied
    folder = tmp_path / "triggers"
    monkeypatch.setattr(triggers, "WORKER_DIR", folder)
    f = folder / "worktrees" / "7.apply"
    triggers.request(f)
    stamp = f.read_text()
    _read_only(folder)                         # the worker's mount is read-only
    reports = []

    def web_removes(tid, got):
        reports.append((tid, got))
        os.chmod(f.parent, 0o755)              # the web app's own, writable mount
        try:
            if not triggers.confirm_taken(f, got):
                raise worker.tasks_api.TasksApiError("409", status=409)
        finally:
            _read_only(folder)

    monkeypatch.setattr(worker.tasks_api, "apply_taken", web_removes)
    assert tick() == [7]
    assert reports == [(7, stamp)]
    # next poll, and a restarted worker (no memory of the run): nothing again
    assert tick() == [7]
    monkeypatch.setattr(worker, "_applying", set())
    assert tick() == [7]
    assert reports == [(7, stamp)]
    os.chmod(f.parent, 0o755)


def test_nothing_starts_before_the_web_app_confirmed(applied, tmp_path, monkeypatch):
    control, tick = applied
    folder = tmp_path / "triggers"
    monkeypatch.setattr(triggers, "WORKER_DIR", folder)
    triggers.request(folder / "worktrees" / "7.apply")

    def down(tid, stamp):
        raise worker.tasks_api.TasksApiError("connection failed")

    monkeypatch.setattr(worker.tasks_api, "apply_taken", down)
    assert tick() == []
    assert (folder / "worktrees" / "7.apply").exists()      # stays for the next poll
    assert worker._applying == set()


def test_old_place_starts_nothing_once_the_folder_is_set(applied, tmp_path, monkeypatch):
    control, tick = applied
    monkeypatch.setattr(triggers, "WORKER_DIR", tmp_path / "triggers")
    monkeypatch.setattr(worker.tasks_api, "apply_taken", lambda *a: pytest.fail("nothing to report"))
    told = []
    monkeypatch.setattr(worker, "_notify_task", lambda tid, title, text, buttons=None: told.append((tid, title, text)))
    (control / "worktrees" / "7.apply").write_text("1.0")     # what a stage agent could write
    (control / "worktrees" / "7.json").write_text("{}")
    assert tick() == []
    assert not (control / "worktrees" / "7.apply").exists()   # dropped, logged
    assert (control / "worktrees" / "7.json").exists()
    # ... and said in the task chat: a tap from before the switch would otherwise just vanish
    (tid, title, text), = told
    assert tid == 7 and title == "Auftrag verworfen" and "Übernehmen" in text and "erneut" in text
    assert tick() == [] and len(told) == 1                    # once per file


def test_start_log_names_the_place_of_the_taps(tmp_path, monkeypatch):
    monkeypatch.setattr(triggers, "WORKER_DIR", None)
    assert triggers.describe(tmp_path) == f"{tmp_path} (control dir; TASKS_TRIGGER_DIR not set)"
    monkeypatch.setattr(triggers, "WORKER_DIR", Path("/triggers"))
    assert triggers.describe(tmp_path) == f"/triggers (TASKS_TRIGGER_DIR; files in {tmp_path} are dropped)"


def _scout_tick(tmp_path, monkeypatch, trigger_dir):
    started = []

    async def fake_run(s, *a):
        started.append(s["id"])
    monkeypatch.setattr(scouts, "run_scout", fake_run)
    monkeypatch.setattr(scouts, "_budget_ok", lambda _b: (False, "Wochenbudget voraus"))   # only a tap starts it
    monkeypatch.setattr(scouts, "_running", set())
    monkeypatch.setattr(scouts.threading, "Thread", lambda target, args, **kw: type("T", (), {
        "start": lambda self: target(*args)})())

    async def go():
        bg: set = set()
        scouts.tick({"scouts": [{"id": "po", "channel": "demo-po"}]}, tmp_path, tmp_path / "control", "x", str(tmp_path), "http://api",
                    bg, trigger_dir)
        await asyncio.gather(*bg)

    def tick():
        asyncio.run(go())
        return list(started)
    return tick


def test_scout_tap_from_the_control_dir_without_the_variable(tmp_path, monkeypatch):
    monkeypatch.setattr(triggers, "WORKER_DIR", None)
    tick = _scout_tick(tmp_path, monkeypatch, None)
    (tmp_path / "control" / "scouts").mkdir(parents=True)
    (tmp_path / "control" / "scouts" / "po.run").write_text("1.0")
    assert tick() == ["po"]
    assert not (tmp_path / "control" / "scouts" / "po.run").exists()
    assert tick() == ["po"]


def test_scout_tap_from_the_trigger_folder_only(tmp_path, monkeypatch):
    folder = tmp_path / "triggers"
    monkeypatch.setattr(triggers, "WORKER_DIR", folder)
    tick = _scout_tick(tmp_path, monkeypatch, folder)
    reports = []

    def taken(api_base, sid, stamp):
        reports.append((api_base, sid, stamp))
        if not triggers.confirm_taken(folder / "scouts" / f"{sid}.run", stamp):
            raise OSError("409")

    monkeypatch.setattr(scouts, "_run_taken", taken)
    told = []
    monkeypatch.setattr(scouts, "_notify", lambda *a: told.append(a))
    (tmp_path / "control" / "scouts").mkdir(parents=True)
    (tmp_path / "control" / "scouts" / "po.run").write_text("1.0")       # old place: not a tap
    assert tick() == []
    assert not (tmp_path / "control" / "scouts" / "po.run").exists() and reports == []
    (api_base, channel, title, text, source), = told                     # the scout's chat says so
    assert (api_base, channel, source) == ("http://api", "demo-po", "scout:po") and "Jetzt laufen lassen" in text
    triggers.request(folder / "scouts" / "po.run")
    stamp = (folder / "scouts" / "po.run").read_text()
    assert tick() == ["po"]
    assert reports == [("http://api", "po", stamp)]
    assert tick() == ["po"]                                               # taken once

    def down(*a):
        raise OSError("connection failed")

    monkeypatch.setattr(scouts, "_run_taken", down)
    triggers.request(folder / "scouts" / "po.run")
    assert tick() == ["po"]                                               # not confirmed: no second run
    assert (folder / "scouts" / "po.run").exists()
