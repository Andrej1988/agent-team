"""What a gate blames on a task (test_gate.py): failures the live branch has
too, runs without a verdict, slow tests of a change, the evidence it leaves."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agent_team.tasks import stage_result
from agent_team.worker import suites, test_gate, workspace

from test_workspace import ENV, git, make_repo

pytestmark = pytest.mark.generic

# The installed pytest itself, so the comparison sees real ids and error lines.
RUN = f"PYTHONPATH={Path(pytest.__file__).parents[1]} COLUMNS=250 {sys.executable} -m pytest -q -p no:cacheprovider"
CMD = (f"(cd {{repo}}; rc=0; {RUN} $AT_PYTEST_ARGS || rc=$?; [ -z \"$AT_SLOW_FILES\" ] || {RUN} $AT_SLOW_FILES || rc=$?; "
       "exit $rc)")
CFG = {"app": suites.Suite("app", CMD, 300, True)}

OLD_RED = "import app\ndef test_old():\n    assert app.price() == 3\n"
FILES = {"app.py": "def price():\n    return 2\ndef tax():\n    return 1\n",
         "tests/conftest.py": "import sys, pathlib\nsys.dont_write_bytecode = True\n"
                              "sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))\n",
         "tests/test_old.py": OLD_RED,
         "tests/test_tax.py": "import app\ndef test_tax():\n    assert app.tax() == 1\n",
         "tests/test_ok.py": "def test_ok():\n    pass\n"}


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(test_gate, "RETRY_LATER_S", 0)


@pytest.fixture()
def system(tmp_path, monkeypatch):
    """A live branch with one red test (test_old)."""
    make_repo(tmp_path / "system" / "app", FILES)
    make_repo(tmp_path / "system" / "lib", {"b.py": "y = 1\n"})
    monkeypatch.setenv("HOME", str(tmp_path))
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    return workspace.Layout(tmp_path / "system", tmp_path / "wt" / "proj", tmp_path / "control")


def change(system, tid, files, repo="app"):
    ws = workspace.ensure(system, tid, ["app", "lib"]) / repo
    for k, v in files.items():
        (ws / k).parent.mkdir(parents=True, exist_ok=True)
        (ws / k).write_text(v)
    workspace.commit(system, tid, "work", ENV)
    return ws


# ---- red on the live branch too ------------------------------------------------

def test_only_old_failures_pass_the_gate_and_are_named(system):
    change(system, 1, {"app.py": FILES["app.py"] + "def new():\n    return 5\n",
                       "tests/test_new.py": "import app\ndef test_new():\n    assert app.new() == 5\n"})
    ev = test_gate.end_gate(system, 1, CFG)
    rec = ev["repos"]["app"]
    assert ev["ok"] and rec["ok"] and rec["known"] == ["tests/test_old.py::test_old"]
    assert "Live-Stand rot" in ev["report"] and "test_old" in ev["report"]
    assert not list(system.wt_root.glob(".vorher-*"))


def test_a_new_failure_next_to_an_old_one_refuses_and_comes_first(system):
    change(system, 2, {"app.py": FILES["app.py"].replace("return 1", "return 7")})
    ev = test_gate.end_gate(system, 2, CFG)
    rec = ev["repos"]["app"]
    assert not ev["ok"] and rec["known"] == ["tests/test_old.py::test_old"]
    assert rec["failed"] == ["tests/test_tax.py::test_tax", "tests/test_old.py::test_old"]


def test_an_old_red_test_failing_in_another_way_is_new(system):
    change(system, 3, {"app.py": FILES["app.py"].replace("return 2", "return 9")})
    rec = test_gate.end_gate(system, 3, CFG)["repos"]["app"]
    assert not rec["ok"] and rec["known"] == []


def test_a_file_the_task_changed_is_never_old(system):
    change(system, 4, {"tests/test_old.py": OLD_RED + "# touched\n"})
    assert not test_gate.end_gate(system, 4, CFG)["ok"]


def test_a_test_the_task_is_about_is_never_old(system):
    change(system, 5, {"app.py": FILES["app.py"] + "x = 1\n"})
    assert not test_gate.end_gate(system, 5, CFG, about="Bitte test_old reparieren")["ok"]
    assert test_gate.end_gate(system, 5, CFG, about="etwas mit test_older")["ok"]


def test_the_user_asked_for_a_repair_then_nothing_is_forgiven(system):
    change(system, 6, {"app.py": FILES["app.py"] + "x = 1\n"})
    test_gate.save(system, 6, suites_baseline={"ok": False, "accepted": True, "repos": {}})   # as older workers store it
    ev = test_gate.end_gate(system, 6, CFG)
    assert not ev["ok"] and "mit" in ev["repos"]["app"]["compare"]


@pytest.mark.parametrize("cfg, files", [
    ({"app": suites.Suite("app", CMD, 300, False)}, {"app.py": FILES["app.py"] + "x = 1\n"}),      # no selects_tests
    (CFG, {"tests/test_bad.py": "import not_there\n"}),                                           # collection error
    ({"app": suites.Suite("app", CMD + "; rc=$?; echo '3 tests skipped (counts as red)'; exit $rc", 300, True)},
     {"app.py": FILES["app.py"] + "x = 1\n"}),                                                    # another reason too
    ({"app": suites.Suite("app", CMD + " | sed 's/^1 failed/2 failed/'; exit 1", 300, True)},
     {"app.py": FILES["app.py"] + "x = 1\n"}),                                                    # list not complete
])
def test_everything_unclear_stays_strict(system, cfg, files):
    change(system, 7, files)
    rec = test_gate.end_gate(system, 7, cfg)["repos"]["app"]
    assert not rec["ok"] and rec["known"] == [] and "Kein Vergleich" in rec["compare"]


def test_a_cut_error_line_is_named_as_the_reason(system):
    """80 columns, a container's default: pytest drops or cuts the line."""
    cfg = {"app": suites.Suite("app", CMD.replace("COLUMNS=250", "COLUMNS=40"), 300, True)}
    change(system, 9, {"app.py": FILES["app.py"] + "x = 1\n"})
    rec = test_gate.end_gate(system, 9, cfg)["repos"]["app"]
    assert not rec["ok"] and rec["known"] == [] and "COLUMNS=250" in rec["compare"]


def test_the_live_branch_is_measured_with_the_settings_a_task_gets(system):
    """Every task works with a copy of the ignored .env files. Without them next
    to the live commit, what such a file turns red counted as the task's fault."""
    main = system.main_root / "app"
    (main / "tests/test_level.py").write_text(
        "import pathlib\ndef test_level():\n"
        "    env = pathlib.Path(__file__).parents[1] / '.env'\n"
        "    assert (env.read_text() if env.exists() else 'LEVEL=critical') == 'LEVEL=critical'\n")
    git(main, "add", "-A")
    git(main, "commit", "-qm", "level")
    (main / ".env").write_text("LEVEL=warning")
    change(system, 10, {"app.py": FILES["app.py"] + "x = 1\n"})
    rec = test_gate.end_gate(system, 10, CFG)["repos"]["app"]
    assert rec["ok"] and sorted(rec["known"]) == ["tests/test_level.py::test_level", "tests/test_old.py::test_old"]
    assert not list(system.wt_root.glob(".vorher-*"))       # no copy of a secret stays behind


@pytest.mark.parametrize("who, old", [("the user", True), ("the task", False), ("the task, by a link", False)])
def test_settings_changed_since_the_task_began(system, who, old):
    """Changed in the live folder: the comparison keeps what the task began with,
    only the code differs. Changed by the task: that is its own doing."""
    main = system.main_root / "app"
    (main / "tests/test_level.py").write_text(
        "import pathlib\ndef test_level():\n"
        "    assert (pathlib.Path(__file__).parents[1] / '.env').read_text() == 'LEVEL=critical'\n")
    git(main, "add", "-A")
    git(main, "commit", "-qm", "level")
    (main / ".env").write_text("LEVEL=warning" if old else "LEVEL=critical")
    (older := system.main_root / "older").write_text("LEVEL=warning")
    ws = change(system, 11, {"app.py": FILES["app.py"] + "x = 1\n"})
    if who == "the user":
        (main / ".env").write_text("LEVEL=critical")
    elif who == "the task":
        (ws / ".env").write_text("LEVEL=warning")
    else:
        (ws / ".env").unlink()
        (ws / ".env").symlink_to(older)
    rec = test_gate.end_gate(system, 11, CFG)["repos"]["app"]
    assert rec["ok"] is old and ("tests/test_level.py::test_level" in rec["known"]) is old


def test_a_folder_a_stage_added_itself_gets_the_settings_first(system):
    """Without them a test was red on both sides, and that hid what the task broke."""
    main = system.main_root / "app"
    (main / "app.py").write_text(FILES["app.py"] + "def fee():\n    return 1\n")
    (main / "tests/test_fee.py").write_text(
        "import pathlib, app\ndef test_fee():\n"
        "    assert (pathlib.Path(__file__).parents[1] / '.env').exists()\n    assert app.fee() == 1\n")
    git(main, "add", "-A")
    git(main, "commit", "-qm", "fee")
    (main / ".env").write_text("A=1")
    ws = workspace.ensure(system, 12, ["lib"]) / "app"
    ws.unlink()                                     # the link to the live checkout
    git(main, "worktree", "add", "-q", "-b", workspace.branch(12), str(ws))
    (ws / "app.py").write_text(FILES["app.py"] + "def fee():\n    return 7\n")
    workspace.commit(system, 12, "work", ENV)
    rec = test_gate.end_gate(system, 12, CFG)["repos"]["app"]
    assert not rec["ok"] and rec["known"] == ["tests/test_old.py::test_old"]


def test_a_git_that_hangs_leaves_no_copy_of_the_settings(system, monkeypatch):
    (system.main_root / "app/.env").write_text("SECRET=1")
    workspace.ensure(system, 1, ["app"])
    real = workspace._git

    def hangs(repo, *args, **kw):
        if args[:2] == ("worktree", "remove"):
            raise workspace.GitTimeout("cut off")
        return real(repo, *args, **kw)
    with pytest.raises(workspace.GitTimeout), test_gate._checkout(system, 1, "app", "HEAD") as tmp:
        assert (tmp / ".env").is_file()
        monkeypatch.setattr(workspace, "_git", hangs)
    assert not tmp.exists()


def test_a_repair_waiting_on_the_live_branch_is_pointed_out(system):
    change(system, 8, {"app.py": FILES["app.py"] + "x = 1\n"})
    main = system.main_root / "app"
    (main / "tests/test_old.py").write_text(OLD_RED.replace("== 3", "== 2"))
    git(main, "commit", "-qam", "repair")
    ev = test_gate.end_gate(system, 8, CFG)
    assert not ev["ok"] and "git merge main" in ev["repos"]["app"]["compare"]


def test_more_failures_than_a_report_shows_are_all_compared(system):
    main = system.main_root / "app"
    many = "import pytest\n@pytest.mark.parametrize('n', range({}))\ndef test_n(n):\n    assert n < 0\n"
    (main / "tests/test_many.py").write_text(many.format(suites.MAX_FAILED + 5))
    git(main, "add", "-A")
    git(main, "commit", "-qm", "many")
    change(system, 9, {"app.py": FILES["app.py"] + "x = 1\n"})
    ev = test_gate.end_gate(system, 9, CFG)
    assert ev["ok"] and ev["repos"]["app"]["known_n"] == suites.MAX_FAILED + 6


def test_a_suite_in_which_nothing_passed_is_never_forgiven():
    red = suites.Result("app", False, 1, 1.0, "1 failed", ["t.py::a"], counts={"failed": 1})
    assert "bestanden" in test_gate._plain_red(red, CFG["app"])


def test_sub_folder_ids_find_their_file_or_stay_new():
    files = ["one/tests/test_a.py", "two/tests/test_b.py", "one/tests/test_b.py"]
    assert test_gate._repo_file(files, "tests/test_a.py") == "one/tests/test_a.py"
    assert test_gate._repo_file(files, "tests/test_b.py") == ""


def test_same_error_ignores_only_what_changes_between_runs():
    same = test_gate.same_error
    assert same("E: <X at 0x7f01> in /tmp/pytest-of-u/pytest-3/a", "E: <X at 0x7faa> in /tmp/pytest-of-u/pytest-41/a")
    assert same("late: 2026-01-02T03:04:05", "late: 2026-01-02T09:08:07")
    assert not same("late: 2026-01-02T03:04:05", "late: 2026-01-03T03:04:05")
    assert not same("assert 3 == 4", "assert 2 == 4")
    assert not same("", "") and not same("AssertionError: ass...", "AssertionError: ass...")
    long = "AssertionError: " + "x" * 80 + "..."
    assert same(long, long)


# ---- the starting point ----------------------------------------------------------

def test_a_start_with_failed_tests_goes_on_with_a_note(system):
    workspace.ensure(system, 10, ["app"])
    action, note = test_gate.baseline(system, 10, {"repos": ["app"]}, CFG, "")
    assert action == "go" and "not your job" in note and "test_old" in note
    assert "test_old" in test_gate.baseline_notice(system, 10)
    assert test_gate.baseline(system, 10, {"repos": ["app"]}, {}, "")[0] == "go"        # stored, not measured again
    change(system, 10, {"app.py": FILES["app.py"] + "x = 1\n"})
    assert test_gate.end_gate(system, 10, CFG)["ok"]                 # and the end agrees with the note


def test_a_start_without_a_verdict_goes_on_and_says_so(system):
    workspace.ensure(system, 11, ["app"])
    cfg = {"app": suites.Suite("app", "sleep 30", 1, True)}
    action, note = test_gate.baseline(system, 11, {"repos": ["app"]}, cfg, "")
    assert action == "go" and "not measured" in note
    assert "nicht gemessen" in test_gate.baseline_notice(system, 11)


def test_a_start_that_cannot_be_compared_still_asks(system):
    main = system.main_root / "app"
    (main / "tests/test_bad.py").write_text("import not_there\n")
    git(main, "add", "-A")
    git(main, "commit", "-qm", "bad")
    workspace.ensure(system, 12, ["app"])
    action, out = test_gate.baseline(system, 12, {"repos": ["app"]}, CFG, "")
    assert action == "ask" and test_gate.REPAIR_OPTION in out and "Sammeln oder Import" in out
    asked = stage_result.parse_stage_result(out)
    assert asked.explained and len(asked.option_details) == 2 and "Sammeln oder Import" in asked.background


def test_a_stored_question_of_an_older_worker_can_still_be_answered(system):
    old = {"ok": False, "repos": {"app": {"ok": False, "summary": "1 failed", "failed": ["t::x"]}}, "report": "t::x"}
    task = {"repos": ["app"]}
    workspace.ensure(system, 13, ["app"])
    test_gate.save(system, 13, suites_baseline=dict(old))
    action, note = test_gate.baseline(system, 13, task, CFG, f"Entscheidung des Users: {test_gate.REPAIR_OPTION}")
    assert action == "go" and "repair these failures" in note
    test_gate.save(system, 13, suites_baseline=dict(old))
    assert test_gate.baseline(system, 13, task, CFG, test_gate.STOP_OPTION)[0] == "stop"
    test_gate.save(system, 13, suites_baseline=dict(old))
    assert "not your job" in test_gate.baseline(system, 13, task, CFG, "")[1]          # retry: measured anew


def test_the_nightly_result_counts_for_the_normal_tests_alone(system):
    head = suites.git_head(workspace.ensure(system, 14, ["app"]) / "app")
    live = {"at": datetime.now().astimezone().isoformat(),
            "repos": {"app": {"ok": False, "default_ok": True, "head": head, "summary": "7 passed"}}}
    assert test_gate.baseline(system, 14, {"repos": ["app"]}, CFG, "", live=live) == ("go", "")


# ---- no verdict -------------------------------------------------------------------

def flaky(tmp_path, first, then="echo '3 passed in 1s'"):
    n = tmp_path / "n"
    return {"app": suites.Suite("app", f"echo x >> {n}; if [ $(wc -l < {n}) -le 1 ]; then {first}; else {then}; fi",
                                4, True)}, n


HANG = "echo 'tests/test_tax.py::test_tax '; sleep 30"


def test_a_time_limit_is_measured_once_more_and_can_pass(system, tmp_path):
    change(system, 20, {"app.py": "x = 1\n"})
    cfg, n = flaky(tmp_path, HANG)
    said = []
    ev = test_gate.end_gate(system, 20, cfg, say=said.append)
    assert ev["ok"] and n.read_text().split()[:2] == ["x", "x"] and "Kein Testergebnis" in said[0]


def test_the_same_time_limit_twice_names_the_test_and_ends(system, tmp_path):
    change(system, 21, {"app.py": "x = 1\n"})
    cfg, n = flaky(tmp_path, HANG, HANG)
    ev = test_gate.end_gate(system, 21, cfg)
    rec = ev["repos"]["app"]
    assert not ev["ok"] and (rec["kind"], rec["first_kind"]) == ("timeout", "timeout")
    assert rec["last_test"] == "tests/test_tax.py::test_tax" and len(n.read_text().split()) == 2


def test_red_tests_elsewhere_save_the_repeat(system, tmp_path):
    change(system, 22, {"app.py": FILES["app.py"].replace("return 1", "return 7")})
    change(system, 22, {"b.py": "y = 2\n"}, "lib")
    n = tmp_path / "n"
    cfg = {**CFG, "lib": suites.Suite("lib", f"echo x >> {n}; sleep 30", 1, True)}
    ev = test_gate.end_gate(system, 22, cfg)
    assert ev["repos"]["lib"]["kind"] == "timeout" and ev["repos"]["lib"]["first_kind"] == ""
    assert n.read_text().split() == ["x"]


def test_last_test_reads_what_the_output_offers():
    assert suites.last_test("tests/a.py ..F\ntests/b.py .") == "tests/b.py"
    assert suites.last_test("tests/a.py::t1 PASSED\ntests/a.py::t2[x y] ") .startswith("tests/a.py::t2")
    assert suites.last_test('tests/a.py ..\n  File "/app/tests/c.py", line 3 in test_hang\n'
                            '  File "/usr/lib/x.py", line 9 in run') == "tests/c.py::test_hang"
    assert suites.last_test("......") == ""


# ---- slow tests of a change ---------------------------------------------------------

def slow_cfg(*rules):
    return suites.load({"test_suites": {"app": {"run": CMD, "timeout_min": 5, "selects_tests": True,
                                                "slow_on_change": list(rules)}}})


def test_slow_on_change_globs_and_bad_entries():
    cfg = slow_cfg({"paths": ["src/engine/**", "lib/**/x_*.py"], "tests": ["tests/test_s.py"]},
                   {"paths": "conf.yaml", "tests": "tests/test_c.py"},
                   {"paths": ["a"]}, {"paths": ["a"], "tests": ["two words.py"]}, "x")["app"]
    assert len(cfg.slow) == 2
    for f, want in (("src/engine/deep/a.py", ["tests/test_s.py"]), ("src/other.py", []),
                    ("lib/x_1.py", ["tests/test_s.py"]), ("lib/a/b/x_1.py", ["tests/test_s.py"]),
                    ("tests/test_s.py", ["tests/test_s.py"]), ("conf.yaml", ["tests/test_c.py"]),
                    ("sub/conf.yaml", [])):
        assert suites.slow_files(cfg, [f]) == want, f


def test_the_gate_and_apply_run_the_slow_tests_of_the_change(system):
    cfg = slow_cfg({"paths": ["app.py"], "tests": ["tests/test_tax.py", "tests/test_gone.py"]})
    ws = change(system, 30, {"notes.cfg": "x\n"})
    assert "slow" not in test_gate.end_gate(system, 30, cfg)
    (ws / "app.py").write_text(FILES["app.py"] + "x = 1\n")
    workspace.commit(system, 30, "code", ENV)
    ev = test_gate.end_gate(system, 30, cfg)
    assert ev["slow"] == {"app": ["tests/test_tax.py"]} and "test_tax" in ev["report"]
    # green without the slow tests is not enough for "Übernehmen"
    st = test_gate.read_state(system, 30)["suites"]
    st["app"]["slow"] = []
    test_gate.save(system, 30, suites=st)
    ran = []
    test_gate.apply_check(system, 30, cfg, ENV, on_run=ran.append)([("app", ws)])
    test_gate.apply_check(system, 30, cfg, ENV, on_run=ran.append)([("app", ws)])
    assert ran == ["app"]


def test_a_script_that_ignores_the_slow_files_gets_no_credit_for_them(system):
    cfg = suites.load({"test_suites": {"app": {"run": "echo 3 passed in 1s", "slow_on_change": [
        {"paths": ["app.py"], "tests": ["tests/test_tax.py"]}]}}})
    change(system, 31, {"app.py": FILES["app.py"] + "x = 1\n"})
    ev = test_gate.end_gate(system, 31, cfg)
    assert "slow" not in ev and "NICHT gelaufen (tests/test_tax.py)" in ev["repos"]["app"]["summary"]
    assert test_gate.read_state(system, 31)["suites"]["app"]["slow"] == []


# ---- "Übernehmen" --------------------------------------------------------------------

def test_apply_goes_through_with_old_failures_and_says_so(system):
    change(system, 40, {"app.py": FILES["app.py"] + "x = 1\n"})
    said = []
    out = workspace.apply(system, 40, ENV, check=test_gate.apply_check(system, 40, CFG, ENV, say=said.append))
    assert out and "tests/test_old.py::test_old" in said[-1]


def test_apply_names_new_failures_first(system):
    ws = change(system, 41, {"app.py": FILES["app.py"].replace("return 1", "return 7")})
    with pytest.raises(test_gate.SuiteRed) as e:
        test_gate.apply_check(system, 41, CFG, ENV)([("app", ws)])
    assert 0 < str(e.value).index("test_tax") < str(e.value).index("test_old")


def test_apply_without_a_verdict_is_no_red_test(system, tmp_path):
    ws = change(system, 42, {"app.py": "x = 1\n"})
    cfg = {"app": suites.Suite("app", "exit 125", 60, True)}
    with pytest.raises(test_gate.NotMeasured) as e:
        test_gate.apply_check(system, 42, cfg, ENV)([("app", ws)])
    assert not e.value.hung and "Test-Suite rot" not in str(e.value)
    cfg, _ = flaky(tmp_path, HANG, HANG)
    with pytest.raises(test_gate.NotMeasured) as e:
        test_gate.apply_check(system, 42, cfg, ENV)([("app", ws)])
    assert e.value.hung


GREEN = {"app": suites.Suite("app", "echo '1 passed in 1s'", 60, True)}


def test_apply_skips_the_same_content_only_on_the_same_day(system):
    ws = change(system, 43, {"app.py": "x = 1\n"})
    test_gate.end_gate(system, 43, GREEN)
    ran = []
    check = test_gate.apply_check(system, 43, GREEN, ENV, on_run=ran.append)
    git(ws, "commit", "-q", "--amend", "-m", "same files, another commit")
    check([("app", ws)])
    assert ran == []
    st = test_gate.read_state(system, 43)["suites"]
    st["app"]["at"] = (datetime.now().astimezone() - timedelta(days=1)).isoformat()
    test_gate.save(system, 43, suites=st)
    check([("app", ws)])
    assert ran == ["app"]
    del st["app"]["at"]                                    # as older workers stored it
    test_gate.save(system, 43, suites=st)
    check([("app", ws)])
    assert ran == ["app", "app"]


def test_a_commit_made_during_the_run_was_not_measured(system):
    """Something still running in the worktree commits while the suite runs."""
    ws = change(system, 46, {"app.py": "x = 1\n"})
    cfg = {"app": suites.Suite("app", "cd {repo} && echo 'x = 2' > app.py && git commit -qam late; echo 1 passed in 1s",
                               60, True)}
    test_gate.end_gate(system, 46, cfg)
    ran = []
    test_gate.apply_check(system, 46, GREEN, ENV, on_run=ran.append)([("app", ws)])
    assert ran == ["app"]
    test_gate.end_gate(system, 46, {"app": suites.Suite("app", cfg["app"].run.replace("x = 2", "x = 3"), 60, True)})
    assert "ATTENTION" in test_gate.review_note(system, 46)


def test_forgiven_failures_are_checked_again_when_the_live_branch_moved(system):
    ws = change(system, 44, {"app.py": FILES["app.py"] + "x = 1\n"})
    assert test_gate.end_gate(system, 44, CFG)["ok"]
    ran = []
    check = test_gate.apply_check(system, 44, CFG, ENV, on_run=ran.append)
    check([("app", ws)])
    assert ran == []
    (system.main_root / "app" / "other.txt").write_text("x\n")
    git(system.main_root / "app", "add", "-A")
    git(system.main_root / "app", "commit", "-qm", "other")
    check([("app", ws)])
    assert ran == ["app"]


def test_green_counts_only_with_the_same_other_repos(system):
    """``depends_on``: the suite reads lib/src, so a change there asks for a new run; lib/doc does not matter."""
    lib = system.main_root / "lib"

    def land(repo, file, text):
        (repo / file).parent.mkdir(exist_ok=True)
        (repo / file).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", file)

    land(lib, "src/a.py", "a = 1\n")
    ws = change(system, 45, {"app.py": "x = 1\n"})
    cfg = {"app": suites.Suite("app", "echo '1 passed in 1s'", 60, True, depends=("lib:src", ))}
    assert test_gate.end_gate(system, 45, cfg)["ran"] == ["app"]
    ran = []
    check = test_gate.apply_check(system, 45, cfg, ENV, on_run=ran.append)
    # the task has its own worktree of lib: that is what its suites see
    land(lib, "src/a.py", "a = 2\n")
    land(ws.parent / "lib", "doc/x.md", "x\n")
    check([("app", ws)])
    assert ran == []
    land(ws.parent / "lib", "src/a.py", "a = 3\n")
    check([("app", ws)])
    assert ran == ["app"]
    check([("app", ws)])                                     # recorded with the new state
    assert ran == ["app"]
    # without that worktree the live checkout counts
    git(lib, "worktree", "remove", "--force", str(ws.parent / "lib"))
    check([("app", ws)])
    assert ran == ["app"] * 2
    land(lib, "src/a.py", "a = 4\n")
    check([("app", ws)])
    assert ran == ["app"] * 3
    st = test_gate.read_state(system, 45)["suites"]
    del st["app"]["deps"]                                    # as older workers stored it
    test_gate.save(system, 45, suites=st)
    check([("app", ws)])
    assert ran == ["app"] * 4


def test_a_dependency_that_is_not_there_never_counts_as_unchanged(system):
    ws = change(system, 47, {"app.py": "x = 1\n"})
    cfg = {"app": suites.Suite("app", "echo '1 passed in 1s'", 60, True, depends=("nowhere", "lib:nofolder"))}
    test_gate.end_gate(system, 47, cfg)
    ran = []
    test_gate.apply_check(system, 47, cfg, ENV, on_run=ran.append)([("app", ws)])
    assert ran == ["app"]


# ---- evidence and state -----------------------------------------------------------------

def test_the_reviewer_sees_which_commit_was_measured(system):
    ws = change(system, 50, {"app.py": FILES["app.py"] + "x = 1\n"})
    assert test_gate.review_note(system, 50) == ""
    assert "Do not take the suites as green" in test_gate.review_note(system, 50, final=True)
    test_gate.end_gate(system, 50, CFG)
    note = test_gate.review_note(system, 50, final=True)
    assert suites.git_head(ws)[:12] in note and "green" in note and "test_old" in note
    assert "lib" in note and "no suite run" in note and "ATTENTION" not in note
    (ws / "late.py").write_text("x = 1\n")
    workspace.commit(system, 50, "later", ENV)
    note = test_gate.review_note(system, 50, final=True)
    assert "ATTENTION" in note and "does NOT cover" in note


def test_the_reviewer_hears_which_old_tests_changed(system):
    old = {f: t for f, t in FILES.items() if test_gate.is_test(f)}
    f, text = sorted(old.items())[0]
    change(system, 60, {"app.py": "x = 1\n", "tests/test_new.py": "def test_n():\n    assert 1\n",
                        f: text + "\ndef test_more():\n    assert 2\n"})
    assert test_gate.changed_tests(system, 60) == []                 # new tests only
    change(system, 61, {f: "def test_other():\n    assert True\n"})
    (row,) = test_gate.changed_tests(system, 61)
    assert row.startswith(f"- app: {f} (") and "removed" in row
    change(system, 62, {f: text + "\n@pytest.mark.skip\ndef test_later():\n    pass\n"})
    assert "skip or xfail" in test_gate.changed_tests(system, 62)[0]
    ws = change(system, 63, {"app.py": "x = 2\n"})
    (ws / f).unlink()
    workspace.commit(system, 63, "less", ENV)
    assert test_gate.changed_tests(system, 63) == [f"- app: {f} (deleted)"]
    assert test_gate.changed_tests_note(system, 60) == ""
    note = test_gate.changed_tests_note(system, 63)
    assert note.startswith("### Existing tests") and f"{f} (deleted)" in note


def test_leftovers_at_the_top_of_a_repo_reach_the_final_review(system):
    ws = change(system, 65, {"app.py": "x = 1\n", "tests/test_more.py": "def test_y():\n    pass\n"})
    top = {f.split("/")[0] for f in FILES}
    assert [r for r in test_gate.new_places(system, 65) if "tests" in top] == []
    change(system, 66, {".old-check/a.py": "x = 1\n", ".old-check/sub/b.py": "x = 1\n", "dump.txt": "x\n"})
    assert test_gate.new_places(system, 66) == ["- app: .old-check/ (2 files)", "- app: dump.txt (1 file)"]
    note = test_gate.new_places_note(system, 66)
    assert note.startswith("### New at the top") and ".old-check/ (2 files)" in note
    assert test_gate.new_places_note(system, 65) == "" and ws


def test_unreadable_test_changes_are_said(system, monkeypatch):
    def broken(*_a):
        raise workspace.GitError("x")
    monkeypatch.setattr(test_gate, "changed_tests", broken)
    assert "not readable" in test_gate.changed_tests_note(system, 64)


def test_an_unreadable_change_never_counts_as_nothing_to_test(system):
    change(system, 51, {"app.py": "x = 1\n"})
    git(system.main_root / "app", "checkout", "-q", "--detach")
    with pytest.raises(workspace.GitError):
        test_gate.end_gate(system, 51, CFG)


def test_a_worktree_without_a_live_repo_is_reported_not_a_crash(system):
    ws = change(system, 52, {"app.py": FILES["app.py"] + "x = 1\n"}).parent
    git(system.main_root / "app", "worktree", "add", "-q", "-b", "side", str(ws / "app-side"))
    ev = test_gate.end_gate(system, 52, CFG)
    assert ev["ok"] and ev["ran"] == ["app"] and "app-side" in ev["skipped"]


def test_state_writers_do_not_lose_each_others_keys(system, monkeypatch):
    import threading
    workspace.ensure(system, 53, ["app"])

    def work(i):
        for n in range(20):
            workspace.update_state(system, 53, lambda st: st.setdefault("suites", {}).update({f"{i}-{n}": 1}))
    ts = [threading.Thread(target=work, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for _ in range(3):
        workspace.write_state(system, 53)
    for t in ts:
        t.join()
    assert len(test_gate.read_state(system, 53)["suites"]) == 80
    before = system.state_path(53).read_text()
    monkeypatch.setattr(workspace.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        test_gate.save(system, 53, suites={})
    assert system.state_path(53).read_text() == before and json.loads(before)
    assert not [f for f in system.state_path(53).parent.iterdir() if f.name.startswith(".")]
