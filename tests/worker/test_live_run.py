"""The daily run on the live checkout (live_run.py): two phases, resume, message."""

from __future__ import annotations

import json
import time

import pytest

from agent_team.worker import live_run, suites

from test_workspace import ENV, git, make_repo

pytestmark = pytest.mark.generic

DAY = "2026-01-02"


def at(hour: int, day: str = DAY, minute: int = 0) -> float:
    return time.mktime(time.strptime(f"{day} {hour:02d}:{minute:02d}", "%Y-%m-%d %H:%M"))


class Night:
    """A live checkout with repos a, b, c; ``<repo>/rc`` = exit code of its
    suite, ``<repo>/slow`` = of its slow file. ``log`` = what ran."""

    def __init__(self, tmp_path, monkeypatch):
        self.main, self.control = tmp_path / "live", tmp_path / "control"
        self.logfile = tmp_path / "ran"
        self.logfile.write_text("")
        self.team = {"test_suites": {}}
        for r in "abc":
            make_repo(self.main / r, {"rc": "0", "slow": "0", "x.txt": "1\n", "warn": "", "warn-slow": ""})
            self.team["test_suites"][r] = {"run": (
                f"if [ -n \"$AT_FULL_ONLY\" ]; then echo {r}-slow >> {self.logfile}; cat {{repo}}/warn-slow; "
                "echo 'default run rc=0 (skipped, AT_FULL_ONLY)'; "
                f"echo \"AT_FULL_RESULT {r} tests/test_s.py slow rc=$(cat {{repo}}/slow) dur=1\"; "
                "exit $(cat {repo}/slow); fi; "
                f"echo {r} >> {self.logfile}; cat {{repo}}/warn; echo 'AT_COVERAGE {r} . {{\"m.py\":[[1],[2]]}}'; "
                "if [ $(cat {repo}/rc) = 0 ]; then echo 3 passed in 1s; exit 0; fi; "
                "echo 'FAILED tests/test_a.py::t - boom'; echo '1 failed in 1s'; exit 1"), "timeout_min": 1}
        self.team["test_suites"]["b"]["timeout_full_min"] = 1
        self.sent: list[tuple] = []
        self.web_up = True
        self.now = at(3)
        self.stop_after = None
        monkeypatch.setattr(suites, "MEMORY_FILE", None)
        monkeypatch.setattr(suites, "HISTORY_FILE", self.control / "suites" / "history.jsonl")
        real = suites.live_full
        monkeypatch.setattr(suites, "live_full", lambda h, m, now=None: real(h, m, now or time.localtime(self.now)))
        for k, v in ENV.items():
            monkeypatch.setenv(k, v)
        self.restart()

    def restart(self, **kw):
        self.live = live_run.LiveRun(self.control, lambda: self.main, lambda: suites.load(self.team),
                                     kw.get("hour", 3), kw.get("channel", "demo-tests"), self._notify, self._stop)

    def _notify(self, *msg):
        if not self.web_up:
            raise OSError("connection refused")
        self.sent.append(msg)

    def _stop(self):
        return self.stop_after is not None and len(self.log) >= self.stop_after

    @property
    def log(self):
        return self.logfile.read_text().split()

    @property
    def state(self):
        return suites.load_live_state(self.control)

    def tick(self, now=None) -> bool:
        """One poll; True when it started something (which then ran to its end)."""
        self.now = now or self.now
        job = self.live.tick(self.now)
        if job:
            job()
        return job is not None

    def set(self, repo, name, value, commit=True):
        (self.main / repo / name).write_text(value)
        if commit:
            git(self.main / repo, "commit", "-qam", "set")

    def crash_in(self, monkeypatch, repo):
        """The worker dies while this repo's suite runs."""
        real = suites.run

        def run(suite, *a, **kw):
            if suite.repo == repo:
                raise SystemExit
            return real(suite, *a, **kw)
        with monkeypatch.context() as m:
            m.setattr(suites, "run", run)
            with pytest.raises(SystemExit):
                self.tick()
        self.restart()


@pytest.fixture()
def night(tmp_path, monkeypatch):
    return Night(tmp_path, monkeypatch)


def test_all_normal_suites_first_then_the_slow_files_once_a_day(night):
    assert not night.tick(at(2))
    assert night.tick(at(3))
    assert night.log == ["a", "b", "c", "b-slow"]
    st = night.state
    assert st["day"] == DAY and "run" not in st and night.sent == []
    assert st["repos"]["b"]["ok"] and st["repos"]["b"]["full"][0]["rc"] == 0 and st["repos"]["b"]["at"]
    assert not {"tail", "coverage"} & set(st["repos"]["a"])
    assert suites.load_coverage(night.control)["a"]["pct"] == 50.0
    recs = [json.loads(x) for x in suites.HISTORY_FILE.read_text().splitlines()]
    assert [(r["repo"], r["mode"], r["gate"]) for r in recs] == [
        ("a", "default", "live"), ("b", "default", "live"), ("c", "default", "live"), ("b", "full", "live")]
    assert not night.tick(at(4)) and night.tick(at(3, "2026-01-03"))


def test_red_goes_to_the_channel_and_heals_once(night):
    night.set("a", "rc", "1")
    night.set("b", "slow", "1")
    night.tick(at(3))
    (title, text, level), = night.sent
    assert title == "🌙 Nachtlauf · Tests rot im Live-Stand: a, b" and level == "important"
    assert "tests/test_a.py::t — boom" in text and "tests/test_s.py [slow]" in text
    assert night.state["repos"]["b"]["default_ok"] is True and night.state["repos"]["b"]["ok"] is False
    night.set("a", "rc", "0")
    # by day, by hand: a is green again; b's slow test was not measured, so it is not "green again"
    (night.control / "suites" / "live.run").touch()
    assert night.tick(at(12))
    assert night.sent[-1][0] == "🧪 Testlauf von Hand · Tests wieder grün: a" and len(night.sent) == 2
    night.set("b", "slow", "0")
    night.tick(at(3, "2026-01-03"))
    assert night.sent[-1][0] == "🌙 Nachtlauf · Tests wieder grün: b" and len(night.sent) == 3


def test_warnings_are_told_once_and_again_when_they_change(night):
    night.set("a", "warn", "AT_WARN 4 tests skipped: no database\n")
    night.tick(at(3))
    (title, text, level), = night.sent
    assert title == "🌙 Nachtlauf · Neue Test-Warnungen: a" and level == "info" and "Warnungen" in text
    assert "a: 4 tests skipped: no database (neu)" in text
    assert night.state["repos"]["a"]["warnings"] == ["4 tests skipped: no database"]
    assert night.state["repos"]["a"]["ok"] is True
    night.restart()
    night.tick(at(3, "2026-01-03"))
    assert len(night.sent) == 1                                         # the same text: silent
    night.set("a", "warn", "")
    night.tick(at(3, "2026-01-04"))
    assert night.sent[1][0] == "🌙 Nachtlauf · Test-Warnungen erledigt: a" and night.sent[1][2] == "info"
    night.tick(at(3, "2026-01-05"))
    assert len(night.sent) == 2 and night.state["warned"] == {}


def test_warnings_stand_in_a_red_message_before_the_details(night):
    night.set("a", "warn", "AT_WARN old\n")
    night.tick(at(3))
    night.set("a", "rc", "1")
    night.set("a", "warn", "")                                          # red: it may not have come that far
    night.set("c", "warn", "AT_WARN new\n")
    night.tick(at(3, "2026-01-03"))
    title, text, level = night.sent[-1]
    assert title == "🌙 Nachtlauf · Tests rot im Live-Stand: a" and level == "important"
    assert text.index("c: new (neu)") < text.index("tests/test_a.py::t")
    assert "erledigt" not in text and night.state["warned"] == {"a": ["old"], "c": ["new"]}


def test_a_warning_of_the_slow_tests_is_not_gone_by_day(night):
    night.set("b", "warn-slow", "AT_WARN slow one\n")
    night.tick(at(3))
    assert night.sent[0][0] == "🌙 Nachtlauf · Neue Test-Warnungen: b"
    (night.control / "suites" / "live.run").touch()
    night.tick(at(12))
    night.tick(at(3, "2026-01-03"))
    assert len(night.sent) == 1


def test_missing_folder_is_red(night):
    night.team["test_suites"]["weg"] = {"run": "echo 1 passed in 1s"}
    night.tick(at(3))
    assert "weg" in night.sent[0][0] and "Ordner fehlt" in night.sent[0][1]
    assert night.state["repos"]["weg"]["ok"] is False


def test_restart_continues_with_the_repos_that_are_left(night, monkeypatch):
    night.set("a", "rc", "1")
    night.crash_in(monkeypatch, "c")
    assert night.log == ["a", "b"] and night.state.get("day") is None
    assert night.tick()
    assert night.log == ["a", "b", "c", "b-slow"]
    assert night.state["day"] == DAY and "a" in night.sent[0][0]        # found before the restart, still reported


def test_restart_measures_a_repo_again_when_its_commit_moved(night, monkeypatch):
    night.crash_in(monkeypatch, "c")
    night.set("a", "x.txt", "2\n")
    night.tick()
    assert night.log == ["a", "b", "a", "c", "b-slow"]


def test_late_restart_leaves_the_slow_files_out_and_says_so(night, monkeypatch):
    night.crash_in(monkeypatch, "c")
    night.tick(at(10))
    assert night.log == ["a", "b", "c"]
    assert night.sent[0][0] == "🌙 Nachtlauf · Langsame Tests nicht gelaufen" and "b" in night.sent[0][1]


def test_a_run_caught_up_by_day_says_so(night):
    night.set("a", "rc", "1")
    night.tick(at(10))
    assert night.log == ["a", "b", "c"]
    assert night.sent[0][0] == "🌙 Nachtlauf (tagsüber nachgeholt) · Tests rot im Live-Stand: a"


def test_two_attempts_a_day_then_one_alarm(night, monkeypatch):
    night.set("a", "rc", "1")
    night.crash_in(monkeypatch, "c")
    night.crash_in(monkeypatch, "c")
    assert night.tick() and night.log == ["a", "b"]                     # no third start
    (title, text, level), = night.sent
    assert title == "🌙 Nachtlauf · abgebrochen" and level == "important"
    assert "Nicht gemessen: c" in text and "Tests rot im Live-Stand: a" in text
    assert not night.tick(at(5)) and len(night.sent) == 1
    assert night.tick(at(3, "2026-01-03"))                              # the next night runs again


def test_manual_run_is_fast_and_does_not_cancel_the_night(night):
    trigger = night.control / "suites" / "live.run"
    trigger.parent.mkdir(parents=True)
    trigger.touch()
    assert night.tick(at(0, minute=30))
    assert night.log == ["a", "b", "c"] and not trigger.exists() and "day" not in night.state
    assert not night.tick(at(1))
    assert night.tick(at(3)) and night.log[3:] == ["a", "b", "c", "b-slow"]


def test_run_belongs_to_the_day_it_started(night):
    night.restart(hour=23)
    night.tick(at(23))
    assert night.state["day"] == DAY
    assert not night.tick(at(1, "2026-01-03")) and night.tick(at(23, "2026-01-03"))


def test_message_is_sent_again_until_the_web_app_took_it(night, monkeypatch):
    night.set("a", "rc", "1")
    night.web_up = False
    night.tick(at(3))
    assert night.sent == [] and night.state["notified"] is False and night.state["day"] == DAY
    assert not night.tick()                                             # not in every poll
    night.restart()
    night.web_up = True
    assert night.tick() and len(night.sent) == 1 and night.state["notified"] is True
    assert not night.tick() and night.log == ["a", "b", "c", "b-slow"]


def test_full_disk_neither_repeats_the_run_nor_loses_the_message(night, monkeypatch):
    night.set("a", "rc", "1")

    def full(*_a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(suites, "save_live_state", full)
    night.tick(at(3))
    assert len(night.sent) == 1 and not night.tick(at(4)) and len(night.log) == 4


def test_coverage_error_does_not_cost_the_message(night, monkeypatch):
    night.set("a", "rc", "1")
    monkeypatch.setattr(suites, "save_coverage", lambda *a, **k: 1 / 0)
    night.tick(at(3))
    assert len(night.sent) == 1 and night.log == ["a", "b", "c", "b-slow"]


def test_error_in_the_run_pauses_and_counts_as_an_attempt(night, monkeypatch):
    monkeypatch.setattr(suites, "run", lambda *a, **k: 1 / 0)
    assert night.tick(at(3))
    assert not night.tick()                                             # not at once again
    for _ in range(2):
        night.live._pause_until = 0
        assert night.tick()
    assert len(night.sent) == 1 and "abgebrochen" in night.sent[0][0]


def test_a_kill_at_any_write_loses_nothing(night, monkeypatch):
    """Killed right after the n-th write of the state, for every n: each repo
    is measured, the red one reported, the day done."""
    night.set("a", "rc", "1")
    real, n = suites.save_live_state, 0
    while True:
        n += 1
        night.logfile.write_text("")
        night.sent.clear()
        suites.live_state_path(night.control).unlink(missing_ok=True)
        night.restart()
        left = [n]

        def save(control, st):
            real(control, st)
            left[0] -= 1
            if left[0] == 0:
                raise SystemExit
        with monkeypatch.context() as m:
            m.setattr(suites, "save_live_state", save)
            try:
                night.tick(at(3))
                killed = False
            except SystemExit:
                killed = True
        night.restart()
        while night.tick(at(3)):
            pass
        assert night.log == ["a", "b", "c", "b-slow"], n
        assert night.state["day"] == DAY and night.state["notified"] is True, n
        assert {m[0] for m in night.sent} == {"🌙 Nachtlauf · Tests rot im Live-Stand: a"}, n
        if not killed:
            break
    assert n > 6


def test_unknown_git_state_is_not_a_clean_checkout(tmp_path):
    assert live_run.uncommitted(tmp_path) and live_run.uncommitted(tmp_path / "gone")


def test_dirty_checkout_is_marked_and_named(night):
    night.set("a", "rc", "1", commit=False)
    night.tick(at(3))
    rec = night.state["repos"]["a"]
    assert rec["dirty"] is True and rec["moved"] is False and night.state["repos"]["b"]["dirty"] is False
    assert "Nicht genau der Commit-Stand gemessen: a (uncommittete Änderungen)" in night.sent[0][1]


def test_commit_during_the_run_is_marked(night):
    spec = night.team["test_suites"]["a"]
    spec["run"] = "cd {repo} && echo 2 > x.txt && git commit -qam moved && echo 3 passed in 1s"
    head = suites.git_head(night.main / "a")
    night.tick(at(3))
    rec = night.state["repos"]["a"]
    assert rec["moved"] is True and rec["head"] == head


def test_waiting_deploy_stops_between_two_repos_without_costing_an_attempt(night):
    night.stop_after = 2
    night.tick(at(3))
    assert night.log == ["a", "b"] and night.state["run"]["attempt"] == 0
    night.stop_after = None
    night.restart()
    night.tick()
    assert night.log == ["a", "b", "c", "b-slow"] and night.state["day"] == DAY


def test_no_second_start_while_running_and_no_channel_is_logged(night, caplog):
    night.set("a", "rc", "1")
    night.restart(channel="")
    job = night.live.tick(at(3))
    assert night.live.tick(at(3)) is None
    job()
    assert night.sent == [] and "channel is not set" in caplog.text
    assert night.live.tick(at(4)) is None


def test_broken_state_file_does_not_break_the_tick(night):
    suites.live_state_path(night.control).parent.mkdir(parents=True)
    suites.live_state_path(night.control).write_text("[1]")
    assert night.tick(at(3)) and night.state["day"] == DAY


def test_state_of_the_old_worker_is_understood(night):
    suites.save_live_state(night.control, {"day": "2026-01-01", "at": "2026-01-01T04:00:00+01:00", "repos": {
        "a": {"ok": False, "head": "h", "summary": "1 failed", "failed": ["t"]}}})
    night.tick(at(3))
    assert night.sent[0][0] == "🌙 Nachtlauf · Tests wieder grün: a"


def test_worker_tick_starts_the_job_in_the_background(night, monkeypatch):
    pytest.importorskip("claude_agent_sdk")
    import asyncio
    from agent_team.worker import worker

    monkeypatch.setattr(worker, "LIVE", night.live)
    monkeypatch.setattr(night.live, "tick", lambda: lambda: night.sent.append("ran"))

    async def poll():
        bg: set = set()
        worker._live_suites_tick(bg)
        await asyncio.gather(*bg)
    asyncio.run(poll())
    assert night.sent == ["ran"]


def test_worker_labels_its_gates_and_notes_the_wait(monkeypatch):
    pytest.importorskip("claude_agent_sdk")
    from agent_team.worker import worker

    seen, notes = [], []
    monkeypatch.setattr(worker.tasks_api, "append_event", lambda tid, kind, ev: notes.append((tid, kind, ev)))

    def gate(*_a, **_kw):
        seen.append(suites._CALLER.get())
        seen[-1].on_wait("app (Task #1)")
        return "go", ""
    monkeypatch.setattr(worker.test_gate, "baseline", gate)
    assert worker._baseline(9, "stage_2", {}, "", {}, {}) == ("go", "")
    assert (seen[0].gate, seen[0].task) == ("baseline", 9) and suites._CALLER.get().task is None
    assert notes[0][:2] == (9, "stage_2") and "app (Task #1)" in json.dumps(notes[0][2], ensure_ascii=False)
