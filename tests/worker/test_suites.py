"""Test suites the worker runs itself (suites.py) and the task gates (test_gate.py)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from agent_team.worker import suites, test_gate, workspace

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


def test_end_gate_runs_changed_repos_only(system):
    ws = workspace.ensure(system, 5, ["app", "lib"])
    assert test_gate.end_gate(system, 5, CFG) is None          # nothing changed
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
    import threading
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
