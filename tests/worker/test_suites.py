"""Test suites the worker runs itself (suites.py) and the task gates (test_gate.py)."""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from agent_team.worker import docker_gc, suites, test_gate, workspace

from test_workspace import ENV, git, make_repo

pytestmark = pytest.mark.generic

PYTEST_RED = """\
tests/test_a.py .F.                                                      [100%]
=================================== FAILURES ===================================
____________________________________ test_b ____________________________________
=========================== short test summary info ============================
FAILED tests/test_a.py::test_b - assert 1 == 2
ERROR tests/test_c.py::test_d - fixture missing
========================= 1 failed, 2 passed, 1 error in 0.12s =========================
"""


def suite(repo: str, cmd: str, timeout_min: float = 1) -> suites.Suite:
    return suites.load({"test_suites": {repo: {"run": cmd, "timeout_min": timeout_min}}})[repo]


def test_load_accepts_string_or_dict_and_skips_empty():
    cfg = suites.load({"test_suites": {"a": "make test", "b": {"run": "x  \n y", "timeout_min": 2},
                                       "c": {"timeout_min": 3}}})
    assert set(cfg) == {"a", "b"}
    assert cfg["a"].timeout_s == suites.DEFAULT_TIMEOUT_MIN * 60
    assert cfg["b"].run == "x y" and cfg["b"].timeout_s == 120
    assert suites.load({}) == {}
    team = suites.load({"test_suites": {"a": "bash {team}/run.sh {repo}"}}, Path("/t d"))
    assert team["a"].run == "bash '/t d'/run.sh {repo}"


def test_parse_pytest_output():
    summary, failed = suites.parse(PYTEST_RED)
    assert summary == "1 failed, 2 passed, 1 error in 0.12s"
    assert failed == ["tests/test_a.py::test_b", "tests/test_c.py::test_d"]
    assert suites.parse("boom\n") == ("boom", [])


def test_placeholders_are_quoted(tmp_path):
    s = suite("r", "echo {repo} {name}")
    assert suites.command(s, Path("/x y/r"), "task-1-suite-r") == "echo '/x y/r' task-1-suite-r"
    assert suites.container_name("live", ".") == "task-live-suite-root"
    assert suites.container_name("12", "My_Repo") == "task-12-suite-my-repo"


def test_run_green_red_and_timeout(tmp_path):
    ok = suites.run(suite("r", "echo '3 passed in 0.1s'"), tmp_path, "n")
    assert ok.ok and ok.code == 0 and ok.summary == "3 passed in 0.1s"
    (tmp_path / "out.txt").write_text(PYTEST_RED)
    red = suites.run(suite("r", "cat {repo}/out.txt; exit 1"), tmp_path, "n")
    assert not red.ok and red.code == 1 and len(red.failed) == 2
    slow = suites.run(suites.Suite("r", "sleep 5", timeout_s=1), tmp_path, "task-test-suite-none")
    assert not slow.ok and slow.code is None and "Zeitüberschreitung" in slow.tail
    ev = suites.evidence([ok, red])
    assert ev["ok"] is False and ev["repos"]["r"]["ok"] is False
    assert "tests/test_a.py::test_b" in suites.report([red])


def test_leftover_container_is_removed_before_the_run(tmp_path, monkeypatch):
    # A "Created" leftover with the same name made docker refuse (exit 125).
    killed = []
    monkeypatch.setattr(suites, "_kill", lambda name: killed.append(name))
    res = suites.run(suite("r", "echo '1 passed in 0.1s'"), tmp_path, "task-9-suite-r")
    assert res.ok and killed[0] == "task-9-suite-r"


def test_memory_adapts_to_measured_peaks(tmp_path, monkeypatch):
    monkeypatch.setattr(suites, "MEMORY_FILE", tmp_path / "memory.json")
    assert suites.memory_plan() == ""                                   # nothing measured: configured limit
    G, M = 1 << 30, 1 << 20
    assert suites.memory_for([100 * M]) == G                            # floor
    assert suites.memory_for([2 * G]) == 3 * G                          # 1.5 x
    assert suites.memory_for([40 * G]) == suites.MEM_MAX                # ceiling
    out = "5 passed in 1s\nAT_MEMORY_PEAK repo-a 2147483648\nAT_MEMORY_PEAK repo-a-sub 104857600\n"
    assert suites.record_peaks(out) == {"repo-a": 2 * G, "repo-a-sub": 100 * M}
    assert suites.memory_plan() == "repo-a=3072m repo-a-sub=1024m"
    for _ in range(suites.PEAKS_KEPT):                                  # the old high peak ages out
        suites.record_peaks("AT_MEMORY_PEAK repo-a 104857600\n")
    assert "repo-a=1024m" in suites.memory_plan()


def test_run_passes_the_plan_and_hides_the_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(suites, "MEMORY_FILE", tmp_path / "memory.json")
    suites.record_peaks("AT_MEMORY_PEAK r 2147483648\n")
    cmd = "echo \"plan=$AT_SUITE_MEMORY\"; echo AT_MEMORY_PEAK r 1073741824; echo '3 passed in 0.1s'"
    res = suites.run(suite("r", cmd), tmp_path, "n")
    assert res.ok and "plan=r=3072m" in res.tail and "AT_MEMORY_PEAK" not in res.tail
    assert suites._load_memory()["r"]["peaks"] == [2 << 30, 1 << 30]


def test_abnormal_retry_uses_the_configured_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(suites, "MEMORY_FILE", tmp_path / "memory.json")
    suites.record_peaks("AT_MEMORY_PEAK r 104857600\n")
    cmd = ('if [ -n "$AT_SUITE_MEMORY" ]; then echo Killed; exit 137; fi; echo "1 passed in 0.1s"')
    res = suites.run(suite("r", cmd), tmp_path, "n")
    assert res.ok                       # first run "OOM" with the measured limit, retry without it


FULL_OUT = """1418 passed, 1 skipped in 130.0s
AT_MEMORY_PEAK r 1073741824
2026-01-02 03:10:00 | INFO | run-suite: default run rc={rc}; starting full mode
11 passed in 356.1s
AT_FULL_RESULT r tests/test_slow.py slow rc=0 wait=60 dur=360 peak=1 mem=6g passed=11 failed=0
"""


def full_suite(tmp_path, body, limit=60):
    (tmp_path / "full.txt").write_text(body)
    return suites.load({"test_suites": {"r": {"timeout_min": 1, "timeout_full_min": limit / 60, "run":
        "if [ -z \"$AT_FULL\" ]; then echo 5 passed in 1s; exit 0; fi; cat {repo}/full.txt; "
        "echo admit=$AT_FULL_ADMIT_TIMEOUT; exit $(cat {repo}/rc)"}}})["r"]


def test_full_mode_only_when_asked_and_supported(tmp_path, monkeypatch):
    monkeypatch.setattr(suites, "MEMORY_FILE", tmp_path / "memory.json")
    monkeypatch.setenv("AT_FULL", "1")                     # never leaks in from the worker's own env
    (tmp_path / "rc").write_text("0")
    s = full_suite(tmp_path, FULL_OUT.format(rc=0))
    fast = suites.run(s, tmp_path, "n")
    assert fast.ok and fast.full is None and fast.summary == "5 passed in 1s"
    assert suites.run(suite("r", "echo \"[$AT_FULL]\"; echo 1 passed"), tmp_path, "n", full=True).full is None
    res = suites.run(s, tmp_path, "n", full=True)
    assert res.ok and res.summary.startswith("1418 passed") and "admit=900" in res.tail
    assert "Vollmodus 1/1 Dateien grün, 7 min" in suites.short([res])
    assert suites._load_memory()["r"]["peaks"] == [1 << 30]    # the normal run's peak only


def test_full_mode_names_the_red_files_and_never_passes_empty(tmp_path):
    (tmp_path / "rc").write_text("1")
    body = (FULL_OUT.format(rc=0)
            + "AT_FULL_RESULT r tests/test_b.py golden rc=1 wait=900 dur=0 mem=8g passed=0 error=admit-timeout\n"
            + "AT_FULL_RESULT r tests/test_c.py slow rc=137 wait=1 dur=9 passed=0\n"
            + "AT_FULL_RESULT r tests/test_d.py slow rc=3 wait=1 dur=9 passed=2 strict_skips=2\n")
    res = suites.run(full_suite(tmp_path, body), tmp_path, "n", full=True)
    assert not res.ok and not suites.abnormal(res)             # a verdict: no second hours-long run
    assert [f.split(" ")[0] for f in res.failed] == ["tests/test_b.py", "tests/test_c.py", "tests/test_d.py"]
    text = suites.report([res])
    assert "1/4" in text and "admit-timeout" in text and "Exit 137" in text and "Umgebung fehlt" in text
    (tmp_path / "rc").write_text("0")
    none = suites.run(full_suite(tmp_path, "5 passed in 1s\n"), tmp_path, "n", full=True)
    assert not none.ok and none.code == 1 and "keine Datei gemeldet" in none.failed[0]


def test_full_mode_crashed_normal_run_is_repeated_without_the_slow_files(tmp_path):
    (tmp_path / "rc").write_text("137")
    body = FULL_OUT.format(rc=137).replace("1418 passed, 1 skipped in 130.0s", "Killed")
    res = suites.run(full_suite(tmp_path, body), tmp_path, "n", full=True)
    assert res.ok and res.summary == "5 passed in 1s" and len(res.full) == 1   # fast repeat + first slow results
    red = suites.run(full_suite(tmp_path, body.replace("rc=0 wait", "rc=1 wait")), tmp_path, "n", full=True)
    assert not red.ok and red.code == 1 and "tests/test_slow.py" in red.failed[0]


def test_time_limit_lets_the_command_clean_up(tmp_path):
    cmd = "trap 'touch {repo}/cleaned; exit 143' TERM; echo 2 passed in 1s; sleep 30 & wait"
    s = suites.Suite("r", cmd, timeout_s=60, timeout_full_s=1)
    t0 = time.monotonic()
    res = suites.run(s, tmp_path, "task-test-suite-none", full=True)
    assert time.monotonic() - t0 < 20 and (tmp_path / "cleaned").exists()
    assert res.code is None and not res.ok and "Zeitlimit" in res.summary


def test_bad_full_limit_means_no_full_mode():
    for bad in ("x", 0, -1):
        assert suites.load({"test_suites": {"r": {"run": "x", "timeout_full_min": bad}}})["r"].timeout_full_s is None


def test_full_mode_at_night_only():
    at = lambda h: time.strptime(f"2026-01-02 {h:02d}", "%Y-%m-%d %H")  # noqa: E731
    assert suites.live_full(3, False, at(3)) and suites.live_full(3, False, at(5))
    assert not suites.live_full(3, False, at(10))              # caught up by day after a restart
    assert not suites.live_full(3, True, at(3))                # the button
    assert suites.live_full(23, False, at(0))


def test_live_due_once_a_day_from_the_hour():
    at = lambda h: time.strptime(f"2026-01-02 {h:02d}", "%Y-%m-%d %H")  # noqa: E731
    assert not suites.live_due({}, 3, at(2))
    assert suites.live_due({}, 3, at(3))
    assert suites.live_due({"day": "2026-01-01"}, 3, at(23))
    assert not suites.live_due({"day": "2026-01-02"}, 3, at(23))


def test_live_message_red_every_day_green_once():
    red = suites.Result("app", False, 1, 1.0, "1 failed", ["t::x"])
    green = suites.Result("app", True, 0, 1.0, "5 passed")
    title, text, level = suites.live_message([red], {})
    assert "app" in title and level == "important" and "t::x" in text
    assert suites.live_message([red], {"repos": {"app": {"ok": False}}})[2] == "important"
    healed = suites.live_message([green], {"repos": {"app": {"ok": False}}})
    assert healed and healed[2] == "info" and "wieder grün" in healed[0]
    assert suites.live_message([green], {"repos": {"app": {"ok": True}}}) is None


# ---- the clock, the kinds, the ids ---------------------------------------------

def test_waiting_for_memory_does_not_use_up_the_time_limit(tmp_path):
    cmd = ("echo AT_WAITING; sleep 1.6; echo AT_STARTED; echo '3 passed in 0.1s'; "
           "echo AT_WAITING; sleep 0.6; echo AT_STARTED")
    res = suites.run(suites.Suite("r", cmd, timeout_s=1), tmp_path, "task-test-suite-none")
    assert res.ok and res.kind == "tests" and 2 <= res.waited < 5
    assert "AT_WAITING" not in res.tail and "AT_STARTED" not in res.tail
    # after the start the limit counts
    slow = suites.run(suites.Suite("r", "echo AT_WAITING; sleep 0.3; echo AT_STARTED; sleep 20", timeout_s=1),
                      tmp_path, "task-test-suite-none")
    assert slow.kind == "timeout" and not slow.ok and slow.code is None and slow.seconds < 10


def test_no_memory_is_admission_not_a_test_failure(tmp_path):
    ran = tmp_path / "ran"
    s = suites.Suite("r", f"echo x >> {ran}; echo AT_WAITING; sleep 20", timeout_s=60, admit_s=1)
    res = suites.run(s, tmp_path, "task-test-suite-none")
    assert not res.ok and res.kind == "admission" and res.waited >= 1
    assert ran.read_text() == "x\n"                                   # not repeated
    text = suites.report([res])
    assert "kein Speicher frei" in text and "kein Testfehler" in text
    assert suites.evidence([res])["repos"]["r"]["kind"] == "admission"


def test_admit_min_and_counts_from_team():
    cfg = suites.load({"test_suites": {"a": {"run": "x", "admit_min": 5, "counts": False},
                                       "b": {"run": "x", "admit_min": "y", "counts": "maybe", "selects_tests": True},
                                       "c": "x"}})
    assert cfg["a"].admit_s == 300 and cfg["a"].strict is False and cfg["a"].counts is False
    assert cfg["b"].admit_s == cfg["c"].admit_s == suites.DEFAULT_ADMIT_MIN * 60
    assert cfg["b"].strict is True and cfg["c"].strict is False


def test_ids_are_exact():
    out = """\
ERROR src.demo.loader: file missing
ERROR    src.demo:loader.py:12 file missing
=========================== short test summary info ============================
FAILED tests/test_a.py::test_x[size 1 - big] - assert x[1] - y
FAILED tests/test_a.py::test_x[size 2 - big] - AssertionError: no
FAILED tests/test_a.py::TestB::test_y[a[0]-[b]] - KeyError: 'k'
FAILED tests/test_a.py::test_crash - worker 'gw4' crashed while running 'tests/test_a.py::test_crash'
FAILED tests/test_a.py::test_crash - worker 'gw5' crashed while running 'tests/test_a.py::test_crash'
ERROR tests/test_c.py - ImportError: no module
ERROR tests/test_d.py
==== 5 failed, 2 passed, 2 errors in 61.20s (0:01:01) ====
ERROR src/late.py - logged after the end
"""
    p = suites.analyse(out)
    assert p.failed == ["tests/test_a.py::test_x[size 1 - big]", "tests/test_a.py::test_x[size 2 - big]",
                        "tests/test_a.py::TestB::test_y[a[0]-[b]]", "tests/test_a.py::test_crash",
                        "tests/test_c.py", "tests/test_d.py"]
    assert p.errors["tests/test_a.py::test_x[size 1 - big]"] == "assert x[1] - y"
    assert p.errors["tests/test_c.py"] == "ImportError: no module" and "tests/test_d.py" not in p.errors
    assert p.counts == {"failed": 5, "passed": 2, "error": 2}


def test_summary_is_pytests_and_all_of_them():
    three = "2 failed, 1 passed in 1.0s\nnoise: 7 errors seen\n359 passed, 43 skipped in 9s\n"
    assert suites.parse(three)[0] == "2 failed, 1 passed in 1.0s | 359 passed, 43 skipped in 9s"
    assert suites.parse("10 passed in 1s\n", "3 errors while sending telemetry\n")[0] == "10 passed in 1s"
    assert suites.parse("ok\n", "Tests: 1 failed, 2 passed\n")[0] == "Tests: 1 failed, 2 passed"
    assert suites.parse("\x1b[32m\x1b[1m3 passed\x1b[0m\x1b[32m in 0.1s\x1b[0m")[0] == "3 passed in 0.1s"


def test_green_run_lists_no_failed_and_red_run_keeps_all(tmp_path):
    res = suites.run(suite("r", "echo 'ERROR src/x.py - logged'; echo '3 passed in 0.1s'"), tmp_path, "n")
    assert res.ok and res.failed == []
    many = "".join(f"FAILED tests/test_a.py::t[{i}] - no\n" for i in range(45))
    (tmp_path / "out").write_text(many + "45 failed in 1s\n")
    red = suites.run(suite("r", "cat {repo}/out; exit 1"), tmp_path, "n")
    assert len(red.failed) == 45 and "… und 15 weitere" in suites.report([red], tail=False)
    ev = suites.evidence([red])["repos"]["r"]
    assert len(ev["failed"]) == suites.MAX_FAILED and ev["failed_n"] == 45


def counted(tmp_path, body, code, **kw):
    """Run a command that prints ``body``; -> (result, number of runs)."""
    (tmp_path / "out").write_text(body)
    n = tmp_path / "n"
    n.unlink(missing_ok=True)
    s = suites.Suite("r", f"echo x >> {n}; cat {{repo}}/out; exit {code}", **kw)
    return suites.run(s, tmp_path, "n"), len(n.read_text().split())


def test_broken_import_is_a_test_verdict_and_not_repeated(tmp_path):
    res, n = counted(tmp_path, "=== short test summary info ===\nERROR tests/test_a.py - ImportError: x\n"
                               "!!! Interrupted: 1 error during collection !!!\n1 error in 0.5s\n", 2)
    assert (res.kind, n, res.failed) == ("tests", 1, ["tests/test_a.py"]) and "Import" in res.summary
    assert "kein Testfehler" not in suites.report([res])
    res, n = counted(tmp_path, "ImportError while loading conftest '/app/tests/conftest.py'.\n", 4)
    assert (res.kind, n, res.failed) == ("tests", 1, ["tests/conftest.py"])
    res, n = counted(tmp_path, "!!! KeyboardInterrupt !!!\n3 passed in 0.5s\n", 2)
    assert (res.kind, n) == ("infra", 2)                                # exit 2 without an error count


def test_killed_test_process_is_repeated_once_then_red(tmp_path):
    crash = ("FAILED tests/a.py::t - worker 'gw0' crashed while running 'tests/a.py::t'\n1 failed, 3 passed in 1s\n")
    res, n = counted(tmp_path, crash, 1)
    assert (res.ok, res.kind, n, res.failed) == (False, "tests", 2, ["tests/a.py::t"])
    flag = tmp_path / "flag"
    (tmp_path / "out").write_text(crash)
    cmd = f"[ -e {flag} ] && {{ echo 4 passed in 1s; exit 0; }}; touch {flag}; cat {{repo}}/out; exit 1"
    assert suites.run(suites.Suite("r", cmd), tmp_path, "n").ok         # it was the memory


def test_green_needs_a_passed_test(tmp_path):
    res, n = counted(tmp_path, "43 skipped in 0.5s\n", 0)
    assert (res.ok, res.kind, res.code, n) == (False, "tests", 1, 1) and "kein Test bestanden" in res.summary
    res, n = counted(tmp_path, "........ [ 45%]\n", 0)                    # pytest without its last line
    assert (res.ok, res.kind, n) == (False, "infra", 2)
    # judged over all runs of the command
    assert counted(tmp_path, "5 skipped in 0.1s\n3 passed in 0.1s\n", 0)[0].ok
    # another runner: its exit code decides, unless team.yaml says otherwise
    assert counted(tmp_path, "ok  demo/pkg 0.1s\n", 0)[0].ok
    assert not counted(tmp_path, "nothing\n", 0, selects=True)[0].ok
    assert not counted(tmp_path, "nothing\n", 0, counts=True)[0].ok
    assert counted(tmp_path, "5 skipped in 0.1s\n", 0, counts=False)[0].ok
    red, n = counted(tmp_path, "FAIL demo/pkg\n", 1, counts=False)
    assert (red.ok, red.kind, n) == (False, "tests", 1)


def test_red_tests_behind_exit_0_are_red(tmp_path):
    """`pytest | tee log` without pipefail."""
    res, n = counted(tmp_path, "FAILED tests/a.py::t - boom\n1 failed, 5 passed in 1s\n", 0)
    assert (res.ok, res.kind, res.code, res.failed, n) == (False, "tests", 1, ["tests/a.py::t"], 1)
    assert not counted(tmp_path, "5 passed, 1 error in 1s\n", 0)[0].ok
    assert counted(tmp_path, "5 passed, 2 xfailed, 1 rerun in 1s\n", 0)[0].ok
    assert counted(tmp_path, "1 failed, 5 passed in 1s\n", 0, counts=False)[0].ok


def test_a_conftest_or_ini_that_stops_pytest_is_a_verdict(tmp_path):
    """The change broke it: the agent's to fix, not "measure again"."""
    for out, code in (("INTERNALERROR> RuntimeError: boom\n\nno tests ran in 0.02s\n", 3),
                      ("ERROR: usage: __main__.py [options]\n__main__.py: error: unrecognized arguments: --x\n", 4)):
        res, n = counted(tmp_path, out, code)
        assert (res.ok, res.kind, n) == (False, "tests", 2) and "conftest" in res.summary
    res, _ = counted(tmp_path, "2026-01-02 03:04:05 | ERROR | no test database\n", 3)
    assert res.kind == "infra"


def test_nothing_selected_in_a_subfolder_is_no_failure(tmp_path):
    s = suites.Suite("r", "echo 'keine ausgewählten Tests in sub'", selects=True)
    assert suites.run(s, tmp_path, "n", {"AT_PYTEST_ARGS": "tests/test_a.py"}).ok
    assert not suites.run(s, tmp_path, "n").ok                         # the whole suite must run something


REAL = """\
import os
import pytest

@pytest.mark.parametrize("v", ["two words", "two other - words", "a[0]", "[x] y"])
def test_ids(v):
    print("ERROR demo.module: a log line")
    assert v == "", "why - it failed"

def test_ok():
    pass
"""


def test_against_real_pytest(tmp_path):
    """The patterns fit what the installed pytest prints, not only our samples."""
    (tmp_path / "test_real.py").write_text(REAL)
    cmd = f"cd {{repo}} && COLUMNS=250 {sys.executable} -m pytest -q -s -p no:cacheprovider"
    res = suites.run(suites.Suite("r", cmd, selects=True), tmp_path, "n")
    assert (res.ok, res.kind, res.code) == (False, "tests", 1)
    assert res.failed == [f"test_real.py::test_ids[{v}]" for v in ("two words", "two other - words", "a[0]", "[x] y")]
    assert all("why - it failed" in res.errors[f] for f in res.failed)
    assert res.counts == {"failed": 4, "passed": 1}
    (tmp_path / "test_real.py").write_text("import not_there\n")
    res = suites.run(suites.Suite("r", cmd), tmp_path, "n")
    assert (res.kind, res.code, res.failed) == ("tests", 2, ["test_real.py"])
    (tmp_path / "conftest.py").write_text("import not_there\n")
    res = suites.run(suites.Suite("r", cmd), tmp_path, "n")
    assert (res.kind, res.code) == ("tests", 4) and res.failed[0].endswith("conftest.py")


def test_against_a_real_killed_xdist_process(tmp_path):
    pytest.importorskip("xdist")
    (tmp_path / "test_kill.py").write_text(
        "import os\ndef test_ok():\n    pass\ndef test_kill():\n    os.kill(os.getpid(), 9)\n")
    n = tmp_path / "n"
    cmd = f"echo x >> {n}; cd {{repo}} && {sys.executable} -m pytest -q -n 1 -p no:cacheprovider"
    res = suites.run(suites.Suite("r", cmd), tmp_path, "n")
    assert (res.ok, res.kind, res.failed) == (False, "tests", ["test_kill.py::test_kill"])
    assert n.read_text().split() == ["x", "x"]


# ---- slow files on their own ----------------------------------------------------

ONLY = ("[ -n \"$AT_FULL_ONLY\" ] && [ -n \"$AT_FULL\" ] || {{ echo '9 passed in 1s'; exit 0; }}; "
        "echo '… | run-suite: default run rc=0 (skipped, AT_FULL_ONLY); full mode'; "
        "echo 'FAILED tests/test_s.py::t - boom'; echo '1 failed in 1s'; "
        "echo 'AT_FULL_RESULT r tests/test_s.py slow rc={rc} dur=60 passed=1{more}'; exit {rc}")


def only(tmp_path, rc, more=""):
    s = suites.Suite("r", ONLY.format(rc=rc, more=more), timeout_full_s=60)
    return suites.run(s, tmp_path, "n", full_only=True)


def test_slow_files_alone_and_merged_with_the_normal_run(tmp_path):
    default = suites.run(suites.Suite("r", ONLY.format(rc=0, more="")), tmp_path, "n")
    assert default.ok and default.full is None
    good = only(tmp_path, 0)
    assert good.ok and good.failed == [] and good.full[0]["file"] == "tests/test_s.py"
    both = suites.merge_full(default, good)
    assert both.ok and both.summary == "9 passed in 1s" and len(both.full) == 1
    assert "Vollmodus 1/1" in suites.short([both])
    bad = suites.merge_full(default, only(tmp_path, 1))
    assert not bad.ok and bad.kind == "tests" and bad.code == 1
    assert bad.failed[0].startswith("tests/test_s.py [slow]") and "tests/test_s.py::t" in bad.failed
    assert suites.report([bad]).count("Vollmodus 0/1") == 1
    waits = suites.merge_full(default, only(tmp_path, 1, " error=admit-timeout"))
    assert not waits.ok and waits.kind == "admission"


def test_a_script_that_does_not_know_full_only_still_works(tmp_path):
    (tmp_path / "rc").write_text("0")
    res = suites.run(full_suite(tmp_path, FULL_OUT.format(rc=0)), tmp_path, "n", full_only=True)
    assert res.ok and res.summary.startswith("1418 passed") and len(res.full) == 1


# ---- warnings ------------------------------------------------------------------

def test_warnings_are_collected_and_never_change_a_verdict(tmp_path):
    words = "echo 'AT_WARN  3 failed, this counts as red '; echo 'AT_WARN same'; echo AT_WARN; echo 'AT_WARN same'; "
    res = suites.run(suites.Suite("r", words + "echo 'AT_WARNING no marker'; echo '2 passed in 1s'", selects=True),
                     tmp_path, "n")
    assert res.ok and res.summary == "2 passed in 1s" and res.counts == {"passed": 2}
    assert res.warnings == ["3 failed, this counts as red", "same"]
    assert "AT_WARN " not in res.tail and "AT_WARNING no marker" in res.tail
    # nor do they make a run count that measured nothing, or hide a red one
    nothing = suites.run(suites.Suite("r", "echo 'AT_WARN 5 passed in 1s'", selects=True), tmp_path, "n")
    assert not nothing.ok and nothing.kind == "infra" and nothing.warnings == ["5 passed in 1s"]
    red = suites.run(suites.Suite("r", words + "echo 'FAILED tests/test_a.py::t - x'; echo '1 failed, 1 passed in 1s'; "
                                               "exit 1", selects=True), tmp_path, "n")
    assert not red.ok and red.other_red == "" and len(red.warnings) == 2
    assert suites.Result.from_dict(red.to_dict()).warnings == red.warnings


def test_warnings_of_both_phases_are_kept_once(tmp_path):
    a = suites.Result("r", True, 0, 1.0, "1 passed", warnings=["x", "y"])
    b = suites.Result("r", True, 0, 1.0, "", full=[{"rc": 0}], warnings=["y", "z"])
    assert suites.merge_full(a, b).warnings == ["x", "y", "z"]


def test_many_warnings_are_cut_in_the_message_new_ones_first():
    res = suites.Result("app", True, 0, 1.0, "1 passed", warnings=[f"old {i} " + "x" * 80 for i in range(30)] + ["fresh"])
    title, text, level = suites.live_message([res], {}, {"app": ["fresh"]}, {})
    assert title == "Neue Test-Warnungen: app" and level == "info"
    assert "- app: fresh (neu)\n- app: old 0" in text and "weitere (alle in live.json)" in text and len(text) < 1300


# ---- the queue ---------------------------------------------------------------

def _queued(q, order, jobs):
    """Start the jobs (what, priority) one after another while the queue is busy."""
    threads = []
    with q.turn("first"):
        for what, prio in jobs:
            def work(what=what, prio=prio):
                with q.turn(what, prio, order.append):
                    order.append(what)
            t = threading.Thread(target=work)
            t.start()
            threads.append(t)
            end = time.monotonic() + 5
            while len(q._waiting) < len(threads) and time.monotonic() < end:
                time.sleep(0.01)
    for t in threads:
        t.join(10)


def test_queue_runs_tasks_first_in_order_and_says_what_is_ahead():
    order = []
    _queued(suites._Queue(), order, [("night", suites.PRIO_LIVE), ("t1", 0), ("t2", 0)])
    assert [o for o in order if o in ("night", "t1", "t2")] == ["t1", "t2", "night"]
    assert "first, t1" in order                                          # t2 waits for both, not for the night


def test_queue_does_not_starve_the_night():
    order = []
    _queued(suites._Queue(max_wait_s=0), order, [("night", suites.PRIO_LIVE), ("t1", 0), ("t2", 0)])
    assert [o for o in order if o in ("night", "t1", "t2")] == ["night", "t1", "t2"]


def test_slow_files_do_not_hold_the_queue(tmp_path):
    with suites._QUEUE.turn("a task's suite"):
        assert only(tmp_path, 0).ok


def test_a_broken_queue_note_does_not_stop_the_run():
    q, order = suites._Queue(), []

    def bad(_ahead):
        raise RuntimeError("web app down")

    def work():
        with q.turn("t", 0, bad):
            order.append("ran")
    with q.turn("first"):
        t = threading.Thread(target=work)
        t.start()
        time.sleep(0.1)
    t.join(10)
    assert order == ["ran"]


# ---- history and today's configuration --------------------------------------------

def test_history_one_line_per_run(tmp_path, monkeypatch):
    f = tmp_path / "c" / "history.jsonl"
    monkeypatch.setattr(suites, "HISTORY_FILE", f)
    (tmp_path / "out.txt").write_text(PYTEST_RED)
    with suites.caller("end", 7):
        suites.run(suite("r", "cat {repo}/out.txt; echo secret-output; exit 1"), tmp_path, "n")
    suites.run(suite("r", "echo 1 passed in 1s"), tmp_path, "n")
    red, green = [json.loads(ln) for ln in f.read_text().splitlines()]
    assert (red["gate"], red["task"], red["repo"], red["kind"], red["ok"]) == ("end", 7, "r", "tests", False)
    assert red["failed"] == ["tests/test_a.py::test_b", "tests/test_c.py::test_d"] and red["counts"]["passed"] == 2
    assert {"head", "waited", "queued", "seconds", "tries", "mode"} <= set(red) and green["task"] is None
    assert "secret-output" not in f.read_text()


def test_history_is_limited_and_never_changes_a_verdict(tmp_path, monkeypatch):
    f = tmp_path / "history.jsonl"
    monkeypatch.setattr(suites, "HISTORY_FILE", f)
    monkeypatch.setattr(suites, "HISTORY_MAX_BYTES", 2000)
    for i in range(30):
        suites.record_history(suites.Result(f"r{i}", True, 0, 1.0, ""), suites.Caller(), "default")
    recs = [json.loads(ln) for ln in f.read_text().splitlines()]
    assert f.stat().st_size <= 2000 and recs[-1]["repo"] == "r29" and len(recs) > 1
    monkeypatch.setattr(suites, "HISTORY_FILE", tmp_path / "out" / "x")
    (tmp_path / "out").write_text("a file, not a folder")
    assert suites.run(suite("r", "echo 1 passed in 1s"), tmp_path, "n").ok


def test_reload_takes_todays_team_yaml_only_when_it_is_whole(tmp_path):
    f = tmp_path / "team.yaml"
    f.write_text("test_suites:\n  a: {run: x, timeout_min: 1}\n  b: {run: y}\n")
    old = suites.load({"test_suites": {"a": {"run": "x", "timeout_min": 1}, "b": {"run": "y"}}}, tmp_path)
    assert suites.reload(old, tmp_path) == old
    f.write_text("test_suites:\n  a: {run: x, timeout_min: 30}\n  b: {run: y}\n  c: {run: z}\n")
    new = suites.reload(old, tmp_path)
    assert new["a"].timeout_s == 1800 and "c" in new
    for broken in ("test_suites:\n  a: {run: x\n", "test_suites:\n  a: {run: x}\n", "", "- 1\n",
                   "test_suites: [1]\n"):
        f.write_text(broken)
        assert suites.reload(new, tmp_path) is new, broken
    f.unlink()
    assert suites.reload(new, tmp_path) is new


def test_reload_from_two_threads_never_goes_back(tmp_path, monkeypatch):
    f = tmp_path / "team.yaml"
    f.write_text("test_suites:\n  a: {run: x, timeout_min: 1}\n")
    old = suites.reload({}, tmp_path)
    f.write_text("test_suites:\n  a: {run: x, timeout_min: 30}\n")
    real, reading, go = suites.load, threading.Event(), threading.Event()

    def slow_load(*a):
        reading.set()
        go.wait(5)
        return real(*a)
    monkeypatch.setattr(suites, "load", slow_load)
    got = []
    first = threading.Thread(target=lambda: got.append(suites.reload(old, tmp_path)))
    first.start()
    assert reading.wait(5)
    second = threading.Thread(target=lambda: got.append(suites.reload(old, tmp_path)))
    second.start()
    second.join(0.3)
    go.set()
    first.join(5)
    second.join(5)
    assert [g["a"].timeout_s for g in got] == [1800, 1800]


def test_broken_memory_file_does_not_stop_a_run(tmp_path, monkeypatch):
    f = tmp_path / "memory.json"
    monkeypatch.setattr(suites, "MEMORY_FILE", f)
    for bad in ('[1]', '{"a": 3}', '{"a": {"peaks": ["x", null]}}', '{"a": {"peaks": 5}}'):
        f.write_text(bad)
        assert suites.memory_plan() == ""
        assert suites.run(suite("r", "echo 1 passed in 1s; echo AT_MEMORY_PEAK a 5"), tmp_path, "n").ok


# ---- task gates --------------------------------------------------------------

@pytest.fixture()
def system(tmp_path, monkeypatch):
    main = tmp_path / "system"
    make_repo(main / "app", {"a.py": "x = 1\n", "check.sh": "grep -q 'x = 1' a.py\n"})
    make_repo(main / "lib", {"b.py": "y = 1\n"})
    monkeypatch.setenv("HOME", str(tmp_path))
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    return workspace.Layout(main, tmp_path / "wt" / "proj", tmp_path / "control")


# "Tests" of app: green while a.py says x = 1.
CFG = {"app": suites.Suite("app", "cd {repo} && sh check.sh && echo '1 passed' || { echo 'FAILED t::x'; exit 1; }")}


def test_baseline_green_goes_and_is_recorded(system):
    workspace.ensure(system, 1, ["app"])
    assert test_gate.baseline(system, 1, {"repos": ["app"]}, CFG, "") == ("go", "")
    st = test_gate.read_state(system, 1)
    assert st["suites_baseline"]["ok"] is True and st["suites"]["app"]["ok"] is True


def test_baseline_without_named_repos_is_skipped(system):
    workspace.ensure(system, 2, [])
    assert test_gate.baseline(system, 2, {"repos": []}, CFG, "") == ("go", "")
    assert test_gate.read_state(system, 2)["suites_baseline"]["skipped"] is True


def test_baseline_red_asks_then_repairs_or_stops(system):
    (system.main_root / "app" / "a.py").write_text("x = 2\n")
    git(system.main_root / "app", "commit", "-qam", "break")
    workspace.ensure(system, 3, ["app"])
    action, out = test_gate.baseline(system, 3, {"repos": ["app"]}, CFG, "")
    assert action == "ask" and '"needs_input"' in out and test_gate.REPAIR_OPTION in out
    # the user picks "repair": go, the prompt says what is red
    action, note = test_gate.baseline(system, 3, {"repos": ["app"]}, CFG,
                                      f"Entscheidung des Users: {test_gate.REPAIR_OPTION}")
    assert action == "go" and "t::x" in note
    # accepted sticks (a later retry does not ask again)
    assert test_gate.baseline(system, 3, {"repos": ["app"]}, CFG, "")[0] == "go"

    workspace.ensure(system, 4, ["app"])
    test_gate.baseline(system, 4, {"repos": ["app"]}, CFG, "")
    action, out = test_gate.baseline(system, 4, {"repos": ["app"]}, CFG,
                                     f"Entscheidung des Users: {test_gate.STOP_OPTION}")
    assert action == "stop" and '"blocked"' in out


def test_baseline_retry_measures_again_on_todays_live_branch(system):
    """Red starting point, then the live branch gets repaired: "retry" runs
    the suite again, on the worktree caught up to the live branch."""
    app = system.main_root / "app"
    (app / "a.py").write_text("x = 2\n")
    git(app, "commit", "-qam", "break")
    workspace.ensure(system, 6, ["app"])
    assert test_gate.baseline(system, 6, {"repos": ["app"]}, CFG, "")[0] == "ask"
    (app / "a.py").write_text("x = 1\n")
    git(app, "commit", "-qam", "repair")
    assert test_gate.baseline(system, 6, {"repos": ["app"]}, CFG, "") == ("go", "")
    assert (system.ws(6) / "app" / "a.py").read_text() == "x = 1\n"


def test_catch_up_never_moves_a_worktree_with_own_work(system):
    app = system.main_root / "app"
    ws = workspace.ensure(system, 7, ["app", "lib"])
    (ws / "app" / "own.py").write_text("z = 1\n")
    git(ws / "app", "add", "-A")
    git(ws / "app", "commit", "-qm", "own")
    (app / "a.py").write_text("x = 3\n")
    git(app, "commit", "-qam", "live moved")
    (system.main_root / "lib" / "b.py").write_text("y = 2\n")
    git(system.main_root / "lib", "commit", "-qam", "live moved")
    (ws / "lib" / "dirty.txt").write_text("wip\n")
    assert workspace.catch_up(system, 7) == []
    assert (ws / "app" / "a.py").read_text() == "x = 1\n"
    (ws / "lib" / "dirty.txt").unlink()
    assert workspace.catch_up(system, 7) == ["lib"]
    assert (ws / "lib" / "b.py").read_text() == "y = 2\n"


def test_classify_code_and_tests():
    code, tests = test_gate.classify(["src/a.py", "tests/test_a.py", "README.md", "web/x.test.ts",
                                      "pkg/b_test.go", "conftest.py", "config.yaml", "app/main.ts"])
    assert code == ["src/a.py", "app/main.ts"]
    assert tests == ["tests/test_a.py", "web/x.test.ts", "pkg/b_test.go", "conftest.py"]


# "Tests" of app that can select files: runs the given test scripts (sh), or check.sh.
SEL = {"app": suites.Suite("app", "cd {repo} && for t in ${AT_PYTEST_ARGS:-check.sh}; do sh $t || "
                                  "{ echo 'FAILED t::x'; exit 1; }; done; echo '1 passed'", 60, True)}


def test_new_code_without_test_is_missing(system):
    ws = workspace.ensure(system, 20, ["app"])
    (ws / "app" / "new.py").write_text("y = 1\n")
    workspace.commit(system, 20, "code only", ENV)
    ev = test_gate.end_gate(system, 20, SEL)
    assert ev["tests"]["missing"] == ["app"] and "neuer Code ohne Test" in ev["report"]


def test_new_test_green_without_the_change_is_vacuous(system):
    ws = workspace.ensure(system, 21, ["app"])
    (ws / "app" / "new.py").write_text("y = 1\n")
    (ws / "app" / "tests").mkdir()
    (ws / "app" / "tests" / "test_new.py").write_text("true\n")               # passes anywhere
    workspace.commit(system, 21, "code + empty test", ENV)
    ev = test_gate.end_gate(system, 21, SEL)
    assert ev["tests"]["missing"] == [] and "app" in ev["tests"]["vacuous"]

    ws = workspace.ensure(system, 22, ["app"])
    (ws / "app" / "new.py").write_text("y = 1\n")
    (ws / "app" / "tests").mkdir()
    (ws / "app" / "tests" / "test_new.py").write_text("test -f new.py\n")    # fails before the task
    workspace.commit(system, 22, "code + real test", ENV)
    ev = test_gate.end_gate(system, 22, SEL)
    assert ev["tests"]["missing"] == [] and ev["tests"]["vacuous"] == {}
    assert not list(system.wt_root.glob(".vorher-*"))                       # temp tree gone


def test_a_new_test_that_only_misses_the_settings_proves_nothing(system):
    """Red before the task because the .env file was not there, not because of the code."""
    (system.main_root / "app" / ".env").write_text("A=1\n")
    ws = workspace.ensure(system, 23, ["app"])
    (ws / "app" / "new.py").write_text("y = 1\n")
    (ws / "app" / "tests").mkdir()
    (ws / "app" / "tests" / "test_new.py").write_text("test -f .env\n")
    workspace.commit(system, 23, "code + test of the settings", ENV)
    assert "app" in test_gate.end_gate(system, 23, SEL)["tests"]["vacuous"]


def test_settings_that_cannot_be_copied_are_a_note_and_no_crash(system, monkeypatch):
    ws = workspace.ensure(system, 24, ["app"])
    (ws / "app" / "new.py").write_text("y = 1\n")
    (ws / "app" / "tests").mkdir()
    (ws / "app" / "tests" / "test_new.py").write_text("test -f new.py\n")
    workspace.commit(system, 24, "code + real test", ENV)

    def refuse(repo, dst, live=None):
        raise PermissionError(13, "Permission denied", str(repo / ".env"))
    monkeypatch.setattr(workspace, "_copy_env_files", refuse)
    ev = test_gate.end_gate(system, 24, SEL)
    assert "Gegenprobe nicht möglich" in ev["tests"]["notes"].get("app", "") and "Permission denied" in ev["tests"]["notes"]["app"]
    assert not list(system.wt_root.glob(".vorher-*"))


def test_end_gate_runs_changed_repos_only(system):
    ws = workspace.ensure(system, 5, ["app", "lib"])
    ev = test_gate.end_gate(system, 5, CFG)                    # nothing changed: said, not silent
    assert ev["ok"] and ev["ran"] == [] and ev["skipped"] == {
        "app": "nicht geändert", "lib": "keine Test-Suite eingerichtet"}
    (ws / "app" / "a.py").write_text("x = 3\n")
    ev = test_gate.end_gate(system, 5, CFG)
    assert ev["ok"] is False and ev["repos"]["app"]["failed"] == ["t::x"]
    (ws / "lib" / "b.py").write_text("y = 2\n")                 # no suite for lib
    (ws / "app" / "a.py").write_text("x = 1\nz = 1\n")
    assert test_gate.end_gate(system, 5, CFG)["ok"] is True


def test_apply_runs_the_suite_after_the_rebase_and_refuses_red(system):
    ws = workspace.ensure(system, 6, ["app"])
    (ws / "app" / "c.py").write_text("c = 1\n")
    workspace.commit(system, 6, "task", ENV)
    assert test_gate.end_gate(system, 6, CFG)["ok"] is True
    # live moves on and breaks the suite in combination
    (system.main_root / "app" / "a.py").write_text("x = 9\n")
    git(system.main_root / "app", "commit", "-qam", "other")
    ran = []
    check = test_gate.apply_check(system, 6, CFG, ENV, on_run=ran.append)
    with pytest.raises(workspace.GitError, match="Test-Suite rot"):
        workspace.apply(system, 6, ENV, check=check)
    assert ran == ["app"]
    assert not (system.main_root / "app" / "c.py").exists()     # live untouched


def test_apply_skips_a_commit_that_was_green_already(system):
    ws = workspace.ensure(system, 7, ["app"])
    (ws / "app" / "c.py").write_text("c = 1\n")
    workspace.commit(system, 7, "task", ENV)
    test_gate.end_gate(system, 7, CFG)
    ran = []
    out = workspace.apply(system, 7, ENV, check=test_gate.apply_check(system, 7, CFG, ENV, on_run=ran.append))
    assert out and ran == []                                    # same commit, nothing rebased
    assert (system.main_root / "app" / "c.py").exists()


def test_write_state_keeps_suite_results(system):
    workspace.ensure(system, 8, ["app"])
    test_gate.save(system, 8, suites={"app": {"head": "h", "ok": True}}, suites_baseline={"ok": True})
    st = workspace.write_state(system, 8)
    assert st["suites"]["app"]["ok"] is True and st["suites_baseline"] == {"ok": True}


def test_suites_run_after_the_last_implement_stage_only():
    impl = {"engineer", "fixer"}.__contains__
    stages = [{"seq": 1, "role": "engineer", "status": "running"},
              {"seq": 2, "role": "engineer", "status": "pending"},
              {"seq": 3, "role": "reviewer", "status": "pending"}]
    assert not test_gate.last_implement(stages, 1, impl)
    stages[0]["status"], stages[1]["status"] = "done", "running"
    assert test_gate.last_implement(stages, 2, impl)          # only the reviewer is left
    stages.append({"seq": 4, "role": "fixer", "status": "pending"})   # re-plan added a fix
    assert not test_gate.last_implement(stages, 2, impl)
    assert test_gate.last_implement(stages, 4, impl)


def test_abnormal_end_is_repeated_once_and_marked(tmp_path):
    flag = tmp_path / "ran"
    # first run dies without a verdict (like an OOM kill), the second passes
    cmd = f"if [ -e {flag} ]; then echo '2 passed in 0.1s'; else touch {flag}; echo '....'; exit 137; fi"
    res = suites.run(suites.Suite("r", cmd), tmp_path, "n")
    assert res.ok and res.summary == "2 passed in 0.1s"
    dead = suites.run(suites.Suite("r", "echo '....'; exit 137"), tmp_path, "n")
    assert not dead.ok and suites.abnormal(dead) and "zweiter Versuch" in dead.tail
    assert "ohne Testergebnis" in suites.report([dead])
    red = suites.Result("r", False, 1, 1.0, "1 failed, 2 passed in 0.1s", ["t::x"])
    assert not suites.abnormal(red)                   # a real test failure is not repeated


def test_suites_never_run_in_parallel(tmp_path):
    log_file = tmp_path / "log"
    cmd = f"echo start >> {log_file}; sleep 0.3; echo end >> {log_file}; echo '1 passed in 0.3s'"
    ts = [threading.Thread(target=suites.run, args=(suites.Suite(f"r{i}", cmd), tmp_path, "n")) for i in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert log_file.read_text().split() == ["start", "end"] * 3


def test_worker_functions_do_not_shadow_its_module_imports():
    """A local named like an imported module makes the whole function see the
    local (UnboundLocalError) — a `usage = …` broke every task run (2026-11-27)."""
    import ast
    src = Path(__file__).resolve().parents[2] / "src" / "agent_team" / "worker" / "worker.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    modules = {a.asname or a.name.split(".")[0] for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))
               for a in n.names if not (isinstance(n, ast.ImportFrom) and n.module and n.level == 0
                                        and a.name[:1].isupper())}
    bad = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in modules:
                    bad.append(f"{fn.name}: {node.id}")
    assert not bad, bad


# ---- line coverage -----------------------------------------------------------

def test_coverage_is_asked_for_parsed_per_subdir_and_hidden(tmp_path):
    cmd = ("echo \"cov=${AT_COVERAGE:-}\"; "
           "echo 'AT_COVERAGE k1 . {\"a.py\":[[1,[3,4]],[2]]}'; "
           "echo 'AT_COVERAGE k2 sub {\"b.py\":[[[1,2]],[]],\"./c.py\":[[],[5]]}'; echo '3 passed in 0.1s'")
    res = suites.run(suite("r", cmd), tmp_path, "n", coverage=True)
    assert res.ok and "cov=1" in res.tail and "AT_COVERAGE" not in res.tail
    assert res.coverage == {"a.py": {"run": [1, [3, 4]], "miss": [2]},
                            "sub/b.py": {"run": [[1, 2]], "miss": []},
                            "sub/c.py": {"run": [], "miss": [5]}}
    res = suites.run(suite("r", "echo \"cov=${AT_COVERAGE:-}\"; echo '1 passed'"), tmp_path, "n")
    assert "cov=\n" in res.tail + "\n" and res.coverage == {}


def test_ranges_round_trip():
    assert suites.to_ranges([5, 1, 2, 3, 9, 10]) == [[1, 3], 5, [9, 10]]
    assert suites.from_ranges([[1, 3], 5]) == {1, 2, 3, 5}
    assert suites.ranges_text({7, 8, 9, 12}) == "7-9, 12"


def test_diff_coverage_counts_changed_statements_only():
    cov = {"a.py": {"run": [[1, 4]], "miss": [[5, 6]]}}
    d = suites.diff_coverage(cov, {"a.py": {2, 5, 6, 20}, "new.py": {1}})   # 20: no statement
    assert (d["covered"], d["relevant"], d["pct"]) == (1, 3, 33.3)
    assert d["uncovered"] == {"a.py": "5-6"} and d["unmeasured"] == ["new.py"]


def test_diff_min_from_team():
    assert suites.diff_min({}) == 80.0
    assert suites.diff_min({"test_coverage": {"diff_min": 0}}) == 0.0
    assert suites.diff_min({"test_coverage": {"diff_min": "x"}}) == 80.0


def test_coverage_history_and_prompt_text(tmp_path):
    r = suites.Result("app", True, 0, 1.0, "1 passed", coverage={
        "a.py": {"run": [[1, 3]], "miss": [4]}, "b.py": {"run": [], "miss": [[1, 4]]},
        "tests/test_a.py": {"run": [[1, 9]], "miss": []}})
    suites.save_coverage(tmp_path, [r], test_gate.is_test, day="2026-01-01")
    r.coverage["b.py"] = {"run": [[1, 4]], "miss": []}
    data = suites.save_coverage(tmp_path, [r], test_gate.is_test, day="2026-01-02")
    rec = data["app"]
    assert rec["history"] == [["2026-01-01", 37.5], ["2026-01-02", 87.5]] and rec["pct"] == 87.5
    assert rec["files"][0][0] == "a.py" and all("tests/" not in f[0] for f in rec["files"])
    text = suites.coverage_text(suites.load_coverage(tmp_path))
    assert "app: 87.5 %" in text and "2026-01-01: 37.5 %" in text and "- a.py: 75.0 % of 4" in text


# Suite that reports coverage of new.py: line 1 executed, 2-3 not.
COV = {"app": suites.Suite("app", "cd {repo} && sh check.sh && echo '1 passed'; "
                                  "[ -n \"$AT_COVERAGE\" ] && echo 'AT_COVERAGE app . "
                                  "{\"new.py\":[[1],[[2,3]]],\"a.py\":[[1],[]]}'; true")}


def test_end_gate_measures_the_changed_lines(system):
    ws = workspace.ensure(system, 23, ["app"])
    (ws / "app" / "new.py").write_text("a = 1\nb = 2\nc = 3\n")
    (ws / "app" / "tests").mkdir()
    (ws / "app" / "tests" / "test_new.py").write_text("x\n")
    workspace.commit(system, 23, "code + test", ENV)
    ev = test_gate.end_gate(system, 23, COV)
    d = ev["tests"]["diff"]["app"]
    assert (d["covered"], d["relevant"]) == (1, 3) and d["uncovered"] == {"new.py": "2-3"}
    assert ev["tests"]["low"] == ["app"] and "1 von 3 geänderten Codezeilen" in ev["report"]
    assert "new.py: 2-3" in ev["report"]
    ev = test_gate.end_gate(system, 23, COV, diff_min=0)          # only measured
    assert ev["tests"]["low"] == [] and "📏 app" in ev["report"]


def test_changed_lines_skip_tests_and_deleted_lines(system):
    ws = workspace.ensure(system, 24, ["app"])
    (ws / "app" / "a.py").write_text("x = 1\ny = 2\n")
    (ws / "app" / "test_a.py").write_text("t\n")
    (ws / "app" / "notes.md").write_text("n\n")
    workspace.commit(system, 24, "edit", ENV)
    assert test_gate.changed_lines(system, 24, "app", ws / "app") == {"a.py": {2}}


# ---- skipping work that cannot change a verdict --------------------------------

# A suite that must not run: it is red and leaves a trace.
NORUN = {"app": suites.Suite("app", "cd {repo} && touch /tmp/at-norun-$$ && echo 'FAILED t::x' && exit 1")}


def _live(head: str, at: str = "", ok: bool = True) -> dict:
    return {"at": at or datetime.now().astimezone().isoformat(timespec="seconds"),
            "repos": {"app": {"ok": ok, "head": head, "summary": "7 passed"}}}


def test_baseline_takes_the_nightly_result_on_the_same_commit(system):
    ws = workspace.ensure(system, 30, ["app"])
    head = suites.git_head(ws / "app")
    task = {"repos": ["app"]}
    action, _ = test_gate.baseline(system, 30, task, NORUN, "", live=_live(head))
    assert action == "go"
    base = test_gate.read_state(system, 30)["suites_baseline"]
    assert base["ok"] and "Nachtlauf" in base["repos"]["app"]["summary"]


def test_baseline_runs_when_the_nightly_result_does_not_fit(system):
    ws = workspace.ensure(system, 31, ["app"])
    head = suites.git_head(ws / "app")
    task = {"repos": ["app"]}
    unclean = [_live(head), _live(head), _live(head)]
    unclean[0]["repos"]["app"]["dirty"] = True
    unclean[1]["repos"]["app"]["moved"] = True
    unclean[2]["repos"]["app"]["at"] = "2020-01-01T03:00:00+01:00"      # the repo's own time counts
    for live in (_live("0" * 40), _live(head, at="2020-01-01T03:00:00+01:00"), _live(head, ok=False), *unclean):
        test_gate.save(system, 31, suites_baseline=None)          # fresh measurement
        action, _ = test_gate.baseline(system, 31, task, NORUN, "", live=live)
        assert action == "ask"                     # the (red) suite really ran


def test_docs_only_change_skips_the_suite_unless_a_test_reads_it(system):
    ws = workspace.ensure(system, 32, ["app"])
    (ws / "app" / "CLAUDE.md").write_text("kurz\n")
    workspace.commit(system, 32, "docs", ENV)
    ev = test_gate.end_gate(system, 32, NORUN)
    assert ev["ok"] is True and ev["docs_only"] == ["app"] and "Nur Doku" in ev["report"]
    check = test_gate.apply_check(system, 32, NORUN, ENV)
    check([("app", ws / "app")])                      # Übernehmen: no suite either

    main = system.main_root
    (main / "app" / "tests").mkdir()
    (main / "app" / "tests" / "test_docs.py").write_text("open('README.md')\n")
    git(main / "app", "add", "-A")
    git(main / "app", "commit", "-qm", "test reads README")
    ws = workspace.ensure(system, 33, ["app"])
    (ws / "app" / "README.md").write_text("neu\n")
    workspace.commit(system, 33, "docs", ENV)
    assert test_gate.end_gate(system, 33, NORUN)["ok"] is False   # a test reads it: suite ran


def test_code_changed_sees_uncommitted_code_but_not_docs(system):
    ws = workspace.ensure(system, 34, ["app"])
    (ws / "app" / "notes.md").write_text("x\n")
    assert test_gate.code_changed(system, 34) is False
    (ws / "app" / "new.py").write_text("y = 1\n")
    assert test_gate.code_changed(system, 34) is True


def test_baseline_takes_another_tasks_result_on_the_same_commit(system):
    # Tasks started together stand on the same live commit: one run serves all.
    task = {"repos": ["app"]}
    workspace.ensure(system, 40, ["app"])
    workspace.ensure(system, 41, ["app"])
    assert test_gate.baseline(system, 40, task, CFG, "")[0] == "go"          # really ran, green
    assert test_gate.baseline(system, 41, task, NORUN, "")[0] == "go"        # NORUN would be red
    assert "anderer Task" in test_gate.read_state(system, 41)["suites_baseline"]["repos"]["app"]["summary"]
    # the live branch moved on: measured again
    (system.main_root / "app" / "c.py").write_text("z = 1\n")
    git(system.main_root / "app", "add", "c.py")
    git(system.main_root / "app", "commit", "-q", "-m", "other")
    workspace.ensure(system, 42, ["app"])
    assert test_gate.baseline(system, 42, task, NORUN, "")[0] == "ask"


class Waiting:
    """Baselines in threads; app's suite holds until ``go`` exists."""

    def __init__(self, system, tmp_path):
        self.system, self.go, self.ran = system, tmp_path / "go", tmp_path / "ran"
        self.ran.write_text("")
        hold = f"echo {{name}} >> {self.ran}; while [ ! -e {self.go} ]; do sleep 0.02; done; echo '1 passed in 1s'"
        self.cfg = {"app": suites.Suite("app", hold), "lib": suites.Suite("lib", "echo '1 passed in 1s'")}
        self.notes, self.result, self.threads = {}, {}, []

    def start(self, tid, repos):
        workspace.ensure(self.system, tid, repos)

        def work():
            with suites.caller("baseline", tid, on_wait=self.notes.setdefault(tid, []).append):
                self.result[tid] = test_gate.baseline(self.system, tid, {"repos": repos}, self.cfg, "")
        self.threads.append(threading.Thread(target=work, daemon=True))
        self.threads[-1].start()
        return self.threads[-1]

    def until(self, what):
        end = time.monotonic() + 30
        while not what():
            assert time.monotonic() < end, (self.notes, self.result)
            time.sleep(0.01)

    def finish(self):
        self.go.touch()
        for t in self.threads:
            t.join(30)


@pytest.fixture()
def waiting(system, tmp_path):
    w = Waiting(system, tmp_path)
    yield w
    w.finish()


def test_a_known_starting_point_does_not_wait_for_another_tasks_baseline(system, waiting):
    workspace.ensure(system, 46, ["lib"])
    assert test_gate.baseline(system, 46, {"repos": ["lib"]}, waiting.cfg, "")[0] == "go"     # lib is known now
    waiting.start(47, ["app"])
    waiting.until(lambda: waiting.ran.read_text())
    waiting.start(48, ["lib"]).join(20)
    assert waiting.result == {48: ("go", "")} and waiting.notes[48] == []


def test_the_same_starting_point_is_waited_for_and_measured_once(system, waiting):
    waiting.start(47, ["app", "lib"])
    waiting.until(lambda: waiting.ran.read_text())
    waiting.start(48, ["app"])
    waiting.until(lambda: waiting.notes.get(48))
    assert "app" in waiting.notes[48][0] and "anderer Task" in waiting.notes[48][0]
    waiting.finish()
    assert set(waiting.result) == {47, 48} and len(waiting.ran.read_text().splitlines()) == 1
    assert len(waiting.notes[48]) == 1


def test_an_unknown_starting_point_says_whose_run_it_waits_for(system, waiting):
    waiting.start(47, ["app"])
    waiting.until(lambda: waiting.ran.read_text())
    waiting.start(48, ["lib"])
    waiting.until(lambda: waiting.notes.get(48))
    assert waiting.notes[48] == ["app (Task #47)"]


def test_baseline_never_shares_a_red_result_or_one_with_own_work(system):
    task = {"repos": ["app"]}
    workspace.ensure(system, 43, ["app"])
    assert test_gate.baseline(system, 43, task, NORUN, "")[0] == "ask"       # red: not stored
    workspace.ensure(system, 44, ["app"])
    assert test_gate.baseline(system, 44, task, CFG, "")[0] == "go"          # ran itself
    # a worktree with own work is measured itself, whatever is stored
    ws = workspace.ensure(system, 45, ["app"])
    (ws / "app" / "a.py").write_text("x = 2\n")
    assert test_gate.baseline(system, 45, task, CFG, "")[0] == "ask"


def test_deploy_files_ignore_docs_tests_and_agent_notes(system):
    ws = workspace.ensure(system, 50, ["app", "lib"])
    (ws / "app" / "README.md").write_text("doc\n")
    (ws / "app" / "tests").mkdir()
    (ws / "app" / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    (ws / "app" / "tests" / "fixture.pdf").write_bytes(b"%PDF \x89")
    (ws / "app" / ".claude").mkdir()
    (ws / "app" / ".claude" / "notes.json").write_text("{}\n")
    workspace.commit(system, 50, "docs and tests", ENV)
    assert test_gate.deploy_files(system, 50) == {}
    (ws / "lib" / "b.py").unlink()                   # a deleted code file counts
    (ws / "app" / "settings.yaml").write_text("a: 1\n")
    workspace.commit(system, 50, "code", ENV)
    assert list(test_gate.deploy_files(system, 50)) == ["app", "lib"]
    # kept in the state file across later writes
    workspace.write_state(system, 50, {"applied": ["x"], "deploy_repos": ["app", "lib"]})
    assert workspace.write_state(system, 50)["deploy_repos"] == ["app", "lib"]


def test_depends_on_reads_a_list_and_ignores_nonsense(caplog):
    def deps(raw):
        return suites.load({"test_suites": {"app": {"run": "x", "depends_on": raw}}})["app"].depends
    assert deps(["lib", "infra:shared/src "]) == ("lib", "infra:shared/src")
    assert deps(None) == () and not caplog.records
    assert deps("lib") == () and deps(["lib", 3, ":x"]) == ("lib",)
    assert len(caplog.records) == 2


# ---- the week in numbers (weekly report) ------------------------------------------------

def _run(repo, ok, head="c1", kind="tests", failed=(), at="2026-11-20T10:00:00+0100", mode="default"):
    return {"at": at, "repo": repo, "ok": ok, "head": head, "kind": kind, "failed": list(failed), "mode": mode}


def test_week_stats_tell_red_from_no_verdict_and_name_unstable_tests():
    cutoff = datetime.fromisoformat("2026-11-19T00:00:00+01:00")
    stats = suites.week_stats([
        _run("shop", False, failed=["t.py::test_a", "t.py::test_b"]), _run("shop", True),
        _run("shop", False, head="c2", failed=["t.py::test_real"]), _run("shop", True, head="c3"),
        _run("shop", False, head="c3", kind="timeout", failed=["t.py::test_cut"]),
        _run("app", True), _run("app", False, mode="full", failed=["s.py::test_slow"]),
        _run("app", False, head="", failed=["t.py::test_x"]), _run("app", True, head=""),
        _run("app", False, at="2026-11-18T23:00:00+0100", failed=["t.py::test_old"]), _run("app", False, at="?"),
        _run("lib", False, kind="infra"),
    ], cutoff)
    assert stats == [
        {"repo": "shop", "runs": 5, "red": 2, "none": 1, "flaky": ["t.py::test_a", "t.py::test_b"]},
        {"repo": "lib", "runs": 1, "red": 0, "none": 1, "flaky": []},
        {"repo": "app", "runs": 4, "red": 2, "none": 0, "flaky": []}]     # another mode or no commit: no proof
    text = suites.week_lines(stats)
    assert "shop: 5 Läufe, 2 rot (40 %), 1 ohne Ergebnis; mal rot, mal grün auf demselben Commit: t.py::test_a" in text
    assert suites.week_lines([]) == "(keine Läufe)"


def test_the_weekly_report_gets_what_the_runs_recorded(tmp_path, monkeypatch):
    """Through the real history file, so that a renamed field is noticed."""
    from agent_team.worker import report
    monkeypatch.setattr(suites, "HISTORY_FILE", tmp_path / "suites" / "history.jsonl")
    who = suites.Caller()
    base = {"repo": "shop", "code": 1, "seconds": 1.0, "summary": "", "head": "c1"}
    suites.record_history(suites.Result(ok=False, failed=["t.py::test_a"], **base), who, "default")
    suites.record_history(suites.Result(ok=True, **base), who, "default")
    with open(suites.HISTORY_FILE, "a", encoding="utf-8") as f:
        f.write("[]\n{broken\n")
    cutoff = datetime.fromisoformat("2000-01-01T00:00:00+00:00")
    text = report.facts([], [], [], {}, {}, {}, cutoff,
                        tests=suites.week_stats(suites.read_history(tmp_path), cutoff))
    assert "- shop: 2 Läufe, 1 rot (50 %); mal rot, mal grün auf demselben Commit: t.py::test_a" in text
    assert suites.read_history(tmp_path / "missing") == []


def test_nothing_starts_from_the_queue_while_the_worker_stops(monkeypatch):
    """The restart would kill the run's script and leave its containers."""
    monkeypatch.setattr(suites, "STOPPING", threading.Event())
    q, ran = suites._Queue(), []

    def work():
        with q.turn("late"):
            ran.append(1)
    with q.turn("first"):
        suites.STOPPING.set()
        t = threading.Thread(target=work, daemon=True)
        t.start()
    with q._cond:
        q._cond.notify_all()
    t.join(0.3)
    assert t.is_alive() and not ran
    suites.STOPPING.clear()
    with q._cond:
        q._cond.notify_all()
    t.join(10)
    assert ran == [1]


def test_active_counts_waiting_runs_too(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(suites, "_run", lambda *a: seen.append(suites.active()))
    suites.run(None, tmp_path, "x")
    assert seen == [1] and suites.active() == 0


def test_only_the_workers_own_suite_containers_are_leftovers():
    def c(name, **labels):
        return docker_gc.Container(name, name, "running", "i", {k.replace("_", "."): v for k, v in labels.items()},
                                   [], [], [])
    own = [c("task-175-suite-data-pg", at_project="shop", at_suite="1"),
           c("task-live-suite-app", at_project="shop", at_suite="1", at_task="3")]
    others = [c("task-175-suite-data", at_project="other", at_suite="1"), c("task-175-suite-data", at_suite="1"),
              c("task-175-pg", at_project="shop", at_suite="1"), c("task-9-suite-x", at_project="shop", at_stage="dev")]
    assert suites.own_leftovers(own + others, "shop") == own


def test_a_gate_in_a_stage_marks_its_containers_as_suite(tmp_path, monkeypatch):
    monkeypatch.setattr(suites, "PROJECT", "shop")
    stage = docker_gc.label_env("shop", 9, "dev")["AT_DOCKER_LABELS"]
    assert suites._suite_labels(stage) == "at.project=shop,at.task=9,at.suite=1"
    assert suites._suite_labels("") == "at.project=shop,at.suite=1"
    seen = {}

    def execute(cmd, env, *a):
        seen.update(env)
        raise OSError("enough")
    monkeypatch.setattr(suites, "_execute", execute)
    suites._run_once(suites.load({"test_suites": {"app": {"run": "true"}}})["app"], tmp_path, "x", {"AT_DOCKER_LABELS": stage})
    assert seen["AT_DOCKER_LABELS"].endswith("at.suite=1") and "at.stage" not in seen["AT_DOCKER_LABELS"]
