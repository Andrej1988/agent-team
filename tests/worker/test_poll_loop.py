"""poll_loop: what the worker starts, and what must not stop it. The real loop
runs against a fake tasks API; agents and periodic jobs are stubs. Rounds are
counted by the loop's own API calls, nothing here waits for a clock."""

from __future__ import annotations

import asyncio
import fcntl
from collections import Counter

import pytest

pytest.importorskip("claude_agent_sdk")  # chat/worker image only
from agent_team.worker import monitor_control, pipeline, scouts, worker  # noqa: E402

IMPL, RELEASE, READ = "implementation-engineer", "integration-ops", "quant"
SLOTS = ("_in_flight_refines", "_execute_slots", "_in_flight_plans", "_in_flight_advise",
         "_in_flight_stage_tasks", "_release_slots", "_release_wait_noted")
CONTROL_TICK = monitor_control.tick
TICKS = ("retry", "control", "workspace", "gc", "live")


def task(tid, status, **kw):
    return {"id": tid, "status": status, "prio": 2, "updated_at": f"2026-01-01T00:00:{tid:02d}", "repos": [], **kw}


class World:
    """The tasks API, the agents and a record of what the loop did."""

    def __init__(self):
        self.tasks: list[dict] = []
        self.stages: dict[int, list[dict]] = {}
        self.polls = 0                      # rounds that got as far as the API
        self.before = {}                    # poll number -> callable, run as that round asks the API
        self.down: set[str] = set()         # statuses the API refuses
        self.started: list = []
        self.finished: list = []
        self.ticks: Counter = Counter()
        self.events: list = []
        self.crash: set = set()
        self.quick: set = set()             # tasks whose agent is done at once
        self.running = self.max_running = 0

    def stage(self, tid, role, seq=1, **kw):
        kind = pipeline.KIND_IMPLEMENT if role in (IMPL, RELEASE) else "advise"
        self.tasks.append(task(tid, "running", **kw))
        self.stages[tid] = [{"seq": seq, "role": role, "kind": kind, "status": "running", "attempt": 1}]

    # -- tasks_api (called from worker threads, one at a time)
    def list_tasks(self, status):
        if status == "refining":
            self.polls += 1
            self.before.pop(self.polls, lambda: None)()
        if status in self.down:
            raise OSError("connection refused")
        return [dict(t) for t in self.tasks if t["status"] == status]

    def list_stages(self, tid):
        got = self.stages[tid]
        if isinstance(got, Exception):
            raise got
        return got

    def ids(self, kind=None):
        return [i for k, i in self.started if kind in (None, k)]


@pytest.fixture()
def world(monkeypatch, tmp_path):
    w = World()
    for name in SLOTS:
        slots = getattr(worker, name)
        monkeypatch.setattr(worker, name, type(slots)())
    monkeypatch.setattr(monitor_control, "CONTROL_DIR", tmp_path)
    monkeypatch.setattr(worker, "POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(worker, "MAX_PARALLEL_REFINES", 2)
    monkeypatch.setattr(worker, "MAX_PARALLEL_EXECUTES", 4)
    monkeypatch.setattr(worker, "_cli_refresh_last", 0.0)
    monkeypatch.setattr(worker, "_uses_workspace", lambda t, s: False)
    monkeypatch.setattr(worker.tasks_api, "list_tasks", w.list_tasks)
    monkeypatch.setattr(worker.tasks_api, "list_stages", w.list_stages)
    monkeypatch.setitem(worker.TEAM, "scouts", [])

    def tick(name, is_async=False):
        def sync(*a, **kw):
            w.ticks[name] += 1
            if name in w.crash:
                raise RuntimeError(f"{name} broke")

        async def asyn(*a, **kw):
            sync()
        return asyn if is_async else sync

    async def no_refresh(now):
        pass

    async def append(tid, kind, event):
        w.events.append((tid, kind, event.get("text")))

    monkeypatch.setattr(worker, "_maybe_refresh_clis", no_refresh)
    monkeypatch.setattr(worker, "_auto_retry", tick("retry", True))
    monkeypatch.setattr(monitor_control, "tick", tick("control"))
    monkeypatch.setattr(worker, "_workspace_tick", tick("workspace"))
    monkeypatch.setattr(worker, "_docker_gc_tick", tick("gc"))
    monkeypatch.setattr(worker, "_live_suites_tick", tick("live"))
    monkeypatch.setattr(scouts, "tick", tick("scouts"))
    monkeypatch.setattr(worker, "_safe_append", append)
    return w


def run(w, monkeypatch, polls):
    """Run poll_loop for ``polls`` complete rounds, then stop it the way a
    signal does. Agents keep working until then, except the ids in ``w.quick``."""
    async def scenario():
        loop = asyncio.get_running_loop()
        stop = []
        go_on = asyncio.Event()
        monkeypatch.setattr(loop, "add_signal_handler", lambda sig, cb: stop.append(cb), raising=False)

        def end():
            stop[0]()
            go_on.set()

        def agent(kind):
            async def one(t, *stage):
                w.started.append((kind, t["id"]))
                if (kind, t["id"]) in w.crash:
                    raise RuntimeError("agent broke")
                w.running += 1
                w.max_running = max(w.max_running, w.running)
                try:
                    if t["id"] not in w.quick:
                        await go_on.wait()
                    await asyncio.sleep(0)
                finally:
                    w.running -= 1
                w.finished.append((kind, t["id"]))
            return one

        monkeypatch.setattr(worker, "refine_one", agent("refine"))
        monkeypatch.setattr(worker, "plan_one", agent("plan"))
        monkeypatch.setattr(worker, "stage_one", agent("stage"))

        def last_round():
            w.tasks = []        # what the agents finish now must not start again
            loop.call_soon_threadsafe(end)

        w.before[polls + 1] = last_round
        await asyncio.wait_for(worker.poll_loop(), 30)

    asyncio.run(scenario())


# ---- restart ---------------------------------------------------------------------

def test_a_running_implement_stage_is_started_again_exactly_once(world, monkeypatch):
    """After a restart the API still says "running": the stage starts afresh,
    and no second time while its agent works."""
    world.stage(1, IMPL)
    run(world, monkeypatch, 6)
    assert world.started == [("stage", 1)] and world.finished == [("stage", 1)]


def test_a_running_release_stage_is_started_again_exactly_once(world, monkeypatch):
    """Pins today's behaviour: a release that ran when the worker died is run
    again without asking (the deployer drains first, a crash does not)."""
    assert RELEASE in worker.CONFIRM_ROLES
    world.stage(1, RELEASE, repos=["demo-monitoring"])
    run(world, monkeypatch, 6)
    assert world.started == [("stage", 1)]


def test_a_task_whose_stage_already_ended_starts_nothing(world, monkeypatch):
    world.stage(1, IMPL)
    world.stages[1][0]["status"] = "done"
    run(world, monkeypatch, 3)
    assert world.started == []


# ---- drain -------------------------------------------------------------------------

def test_a_drain_file_from_before_the_start_is_removed(world, monkeypatch, tmp_path):
    (tmp_path / "drain").touch()
    world.stage(1, IMPL)
    run(world, monkeypatch, 2)
    assert not (tmp_path / "drain").exists() and world.ids() == [1]


def test_while_draining_nothing_starts_and_afterwards_it_does(world, monkeypatch, tmp_path):
    world.stage(1, IMPL)
    world.tasks += [task(2, "planning"), task(3, "refining")]
    drain, real, looked = tmp_path / "drain", worker.draining, []

    def draining():
        if not looked:
            drain.touch()                      # the deploy asks right after the start
        if len(looked) == 5:
            assert world.started == [] and world.polls == 0 and not world.ticks
            drain.unlink()                     # ... and is done (or gave up)
        looked.append(real())
        return looked[-1]

    monkeypatch.setattr(worker, "draining", draining)
    run(world, monkeypatch, 2)
    assert looked[:6] == [True] * 5 + [False]
    assert sorted(world.ids()) == [1, 2, 3]


def test_what_runs_when_the_drain_begins_may_finish(world, monkeypatch, tmp_path):
    world.stage(1, IMPL)
    looked, real = [], worker.draining

    def draining():
        looked.append(1)
        if len(looked) == 3:
            (tmp_path / "drain").touch()
            world.tasks.append(task(2, "planning"))
        if len(looked) == 8:
            assert world.ids() == [1] and world.running == 1
            (tmp_path / "drain").unlink()
        return real()

    monkeypatch.setattr(worker, "draining", draining)
    run(world, monkeypatch, 4)
    assert ("stage", 1) in world.finished and world.ids() == [1, 2]


# ---- the API is away ------------------------------------------------------------------

def test_api_down_at_the_start_and_back_later(world, monkeypatch, caplog):
    world.stage(1, IMPL)
    world.down = {"refining"}
    seen = {}
    world.before[4] = lambda: (seen.update(world.ticks), world.down.clear())
    monkeypatch.setattr(worker.log, "propagate", True)
    with caplog.at_level("INFO", logger=worker.log.name):
        run(world, monkeypatch, 6)
    assert world.started == [("stage", 1)]
    # said once each way, not every round
    text = caplog.text
    assert text.count("tasks API unreachable") == 1 and text.count("reachable again") == 1
    # jobs that need the API pause meanwhile, the control folder (login, upgrade) does not
    assert seen == {"retry": 1, "workspace": 1, "gc": 1, "live": 1, "control": 4}
    assert world.ticks["workspace"] > 1


def test_api_going_away_does_not_touch_a_running_stage(world, monkeypatch):
    world.stage(1, IMPL)
    world.before[2] = lambda: world.down.add("refining")
    world.before[5] = lambda: world.down.clear()
    run(world, monkeypatch, 7)
    assert world.started == [("stage", 1)] and world.finished == [("stage", 1)]


def test_refines_go_on_when_only_the_pipeline_statuses_fail(world, monkeypatch):
    world.down = {"planning"}
    world.tasks = [task(1, "refining"), task(2, "planning")]
    run(world, monkeypatch, 3)
    assert world.started == [("refine", 1)]


def test_one_task_whose_stages_cannot_be_read_does_not_stop_the_others(world, monkeypatch):
    world.stage(1, IMPL, repos=["demo-lstm"])
    world.stage(2, IMPL, repos=["demo-tax"])
    world.stages[1] = OSError("timeout")
    run(world, monkeypatch, 3)
    assert world.started == [("stage", 2)]


# ---- errors ------------------------------------------------------------------------------

def test_an_agent_that_breaks_frees_its_slot_and_the_loop_goes_on(world, monkeypatch):
    monkeypatch.setattr(worker, "MAX_PARALLEL_EXECUTES", 1)
    world.stage(1, IMPL)
    world.crash.add(("stage", 1))
    world.before[3] = lambda: (world.tasks.clear(), world.stage(2, IMPL))
    run(world, monkeypatch, 5)
    assert ("stage", 2) in world.finished
    assert not worker._execute_slots and not worker._in_flight_stage_tasks


@pytest.mark.parametrize("job", ["retry", "control", "workspace", "gc", "live", "scouts"])
def test_a_periodic_job_that_breaks_does_not_stop_the_loop(world, monkeypatch, job):
    monkeypatch.setitem(worker.TEAM, "scouts", [{"id": "demo"}])
    world.crash.add(job)
    world.stage(1, IMPL)
    run(world, monkeypatch, 4)
    assert world.ids() == [1] and world.ticks[job] >= 4
    assert all(world.ticks[t] >= 4 for t in TICKS)              # the other jobs go on too


def test_an_error_that_stays_is_logged_once(monkeypatch, caplog):
    monkeypatch.setattr(worker, "_tick_errors", {})
    monkeypatch.setattr(worker.log, "propagate", True)
    err = ["disk full"]

    def job():
        if err:
            raise OSError(err[0])
    for _ in range(3):
        worker._guarded("demo", job)
    assert caplog.text.count("demo tick failed") == 1
    err[0] = "other"
    worker._guarded("demo", job)
    assert caplog.text.count("demo tick failed") == 2
    err.clear()
    worker._guarded("demo", job)
    err.append("other")                                         # back after it was gone: said again
    worker._guarded("demo", job)
    assert caplog.text.count("demo tick failed") == 3


def test_a_request_file_with_the_wrong_shape_does_not_stop_the_loop(world, monkeypatch, tmp_path):
    """The real control tick: the file is written by the web app."""
    monkeypatch.setattr(monitor_control, "tick", CONTROL_TICK)
    (tmp_path / "cli-upgrade.request").write_text("[]")
    world.stage(1, IMPL)
    run(world, monkeypatch, 3)
    assert world.ids() == [1]


# ---- who may start ---------------------------------------------------------------------------

def test_paused_by_the_user_starts_nothing(world, monkeypatch):
    world.stage(1, IMPL, user_paused_at="2026-01-01T00:00:00+01:00")
    world.tasks += [task(2, "planning", user_paused_at="x"), task(3, "refining", user_paused_at="x")]
    run(world, monkeypatch, 3)
    assert world.started == []


def test_a_refined_task_is_picked_up_only_with_a_reply(world, monkeypatch):
    world.tasks = [task(1, "refining", refined_spec="done"),
                   task(2, "refining", refined_spec="done", pending_reply="and?")]
    run(world, monkeypatch, 3)
    assert world.started == [("refine", 2)]


def test_implement_stages_share_no_repo_and_keep_to_the_cap(world, monkeypatch):
    monkeypatch.setattr(worker, "MAX_PARALLEL_EXECUTES", 2)
    world.stage(1, IMPL, repos=["demo-lstm"])
    world.stage(2, IMPL, repos=["demo-lstm", "demo-tax"])       # shares one with 1
    world.stage(3, IMPL, repos=["demo-swing"], prio=3)
    world.stage(4, IMPL, repos=["demo-weekly"], prio=3)          # over the cap
    run(world, monkeypatch, 4)
    assert world.ids() == [1, 3] and world.max_running == 2


def test_releases_go_first_and_one_at_a_time_per_repo(world, monkeypatch):
    monkeypatch.setattr(worker, "MAX_PARALLEL_EXECUTES", 1)
    world.stage(1, IMPL, repos=["demo-tax"], prio=1)
    world.stage(2, RELEASE, repos=["demo-lstm"], prio=3)
    run(world, monkeypatch, 3)
    assert world.ids() == [2]


def test_a_release_waits_for_the_one_on_the_same_repo_and_then_runs(world, monkeypatch):
    world.stage(1, RELEASE, repos=["demo-lstm"])
    world.stage(2, RELEASE, repos=["demo-lstm"])
    world.quick = {1}
    seen = []
    # task 1 ends: the API no longer shows its stage as running
    real = world.list_stages

    def list_stages(tid):
        if tid == 1 and ("stage", 1) in world.finished:
            world.stages[1][0]["status"] = "done"
        if tid == 2:
            seen.append(tuple(world.ids()))
        return real(tid)

    monkeypatch.setattr(worker.tasks_api, "list_stages", list_stages)
    run(world, monkeypatch, 8)
    assert world.ids() == [1, 2]
    notes = [e for e in world.events if e[0] == 2]
    assert len(notes) == 1 and "#1" in notes[0][2]              # said once, not every round


def test_read_only_stages_and_refines_share_the_cap(world, monkeypatch):
    world.stage(1, READ)
    world.stage(2, READ)
    world.tasks.append(task(3, "refining"))
    run(world, monkeypatch, 4)
    assert world.ids() == [1, 2] and world.max_running == 2


@pytest.mark.parametrize("status", ["planning", "refining"])
def test_the_read_only_cap_holds_within_one_round(world, monkeypatch, status):
    world.tasks = [task(i, status) for i in range(1, 6)]
    run(world, monkeypatch, 3)
    assert world.max_running == worker.MAX_PARALLEL_REFINES


# ---- stopping -----------------------------------------------------------------------------------

def test_a_stop_waits_for_what_runs(world, monkeypatch):
    world.stage(1, IMPL)
    world.tasks.append(task(2, "planning"))
    run(world, monkeypatch, 2)
    assert sorted(world.finished) == [("plan", 2), ("stage", 1)] and world.running == 0


# ---- only one worker ------------------------------------------------------------------------------

def test_a_second_worker_exits(tmp_path, monkeypatch):
    lock = tmp_path / "worker.lock"
    monkeypatch.setattr(worker, "_LOCK_PATH", str(lock))
    monkeypatch.setattr(worker, "_lock_fh", None)
    with lock.open("w") as other:
        other.write("4711\n")
        other.flush()
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(SystemExit) as e:
            worker._acquire_singleton_lock()
        assert e.value.code == 2
        worker._lock_fh.close()
    worker._acquire_singleton_lock()                     # the other one is gone
    assert lock.read_text().strip() == str(worker.os.getpid())
    worker._lock_fh.close()
