"""One stage from start to callback (worker.stage_one): baseline, agent, end gate."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("claude_agent_sdk")  # chat/worker image only
from agent_team.tasks import stage_result  # noqa: E402
from agent_team.worker import suites, test_gate, worker, workspace  # noqa: E402

from stage_kit import GREEN, Kit, section  # noqa: E402
from test_workspace import git  # noqa: E402

IMPL, TESTS, REVIEW, RELEASE = "implementation-engineer", "test-engineer", "reviewer", "integration-ops"


@pytest.fixture()
def kit(tmp_path, monkeypatch):
    return Kit(tmp_path, monkeypatch)


def run(kit, stage):
    asyncio.run(worker.stage_one(kit.task, stage))


def edits(name="new.cfg", repo="app"):
    def work(cwd):
        with open(f"{cwd}/{repo}/{name}", "a", encoding="utf-8") as f:
            f.write("z\n")
    return work


# ---- when the end gate runs -----------------------------------------------------

def test_a_release_stage_still_to_come_does_not_hold_the_gate_back(kit):
    workspace.ensure(kit.ws, 7, ["app", "lib"])
    kit.agent = edits()
    run(kit, kit.plan(IMPL, TESTS, REVIEW, RELEASE, running=2))
    ev = kit.done[0].ev["suites"]
    assert ev["ok"] and ev["ran"] == ["app"] and ev["skipped"] == {"lib": "keine Test-Suite eingerichtet"}


def test_the_gate_waits_for_the_last_working_stage(kit):
    kit.agent = edits()
    run(kit, kit.plan(IMPL, TESTS, REVIEW, RELEASE, running=1))
    assert "suites" not in kit.done[0].ev


def test_an_unknown_role_to_come_counts_as_work(kit):
    kit.plan(IMPL, "no-such-role", running=1)
    assert not worker._last_implement(7, 1)
    kit.plan(IMPL, RELEASE, running=1)
    assert worker._last_implement(7, 1)


def test_pull_request_mode_gates_before_the_review_and_again_only_for_changes(kit, monkeypatch):
    monkeypatch.setattr(workspace, "APPLY_MODE", "pr")
    kit.agent = edits()
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=1))
    assert kit.done[0].ev["suites"]["ran"] == ["app"]
    kit.agent = lambda cwd: None
    before = kit.suite_runs()
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=3))
    ev = kit.done[-1].ev["suites"]
    assert ev["ran"] == [] and "heute schon grün" in ev["skipped"]["app"] and kit.suite_runs() == before
    kit.agent = edits("fix.cfg")
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=3))
    assert kit.done[-1].ev["suites"]["ran"] == ["app"]


def test_the_web_app_can_look_into_the_change_when_the_result_arrives(kit):
    seen = []
    complete = kit.api.stage_complete

    def arrives(*a):
        seen.append((workspace.read_state(kit.ws, 7)["repos"]["app"], (kit.ws.control / "worktrees" / "7.diff").read_text()))
        complete(*a)
    kit.api.stage_complete = arrives

    def work(cwd):
        with open(f"{cwd}/app/a.py", "a", encoding="utf-8") as f:
            f.write("URL = 'https://shop.de/x'\n")
    kit.agent = work
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=1))
    state, diff = seen[0]
    assert state["ahead"] == 1 and state["new_hosts"] == [["shop.de", "a.py"]] and "https://shop.de/x" in diff


def test_a_failing_commit_never_costs_the_result(kit, monkeypatch):
    monkeypatch.setattr(workspace, "write_state", lambda *a: 1 / 0)
    kit.agent = edits()
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=1))
    assert len(kit.done) == 1 and not kit.failed


def test_unfinished_work_is_not_measured(kit):
    kit.agent, kit.result = edits(), section("needs_input", questions=["?"])
    run(kit, kit.plan(IMPL, REVIEW))
    assert "noch nicht fertig" in kit.done[0].ev["suites"]["skipped"]["*"]


def test_every_last_stage_says_why_nothing_ran(kit, monkeypatch):
    run(kit, kit.plan(IMPL, REVIEW))
    assert kit.done[0].ev["suites"]["skipped"]["app"] == "nicht geändert"
    kit.suite("")
    run(kit, kit.plan(IMPL, REVIEW))
    assert "keine Test-Suiten" in kit.done[1].ev["suites"]["skipped"]["*"]
    monkeypatch.setattr(worker, "WS", None)
    run(kit, kit.plan(IMPL, REVIEW))
    assert "Arbeitsordner" in kit.done[2].ev["suites"]["skipped"]["*"]


def test_a_gate_that_breaks_never_passes(kit, monkeypatch):
    kit.agent = edits()
    monkeypatch.setattr(test_gate, "end_gate", lambda *a, **k: 1 / 0)
    run(kit, kit.plan(IMPL, REVIEW))
    ev = kit.done[0].ev["suites"]
    assert ev["ok"] is False and ev["repos"]["(worker)"]["kind"] == "infra"


def test_a_skipped_code_only_stage_still_gates(kit, monkeypatch):
    monkeypatch.setattr(worker, "CODE_ONLY_ROLES", {TESTS})
    kit.agent = edits("settings.yaml")
    run(kit, kit.plan(IMPL, TESTS, REVIEW, RELEASE, running=1))
    run(kit, kit.plan(IMPL, TESTS, REVIEW, RELEASE, running=2))
    assert len(kit.runs) == 1 and "Übersprungen" in kit.done[1].text
    assert kit.done[1].ev["suites"]["ran"] == ["app"]


def test_a_test_task_without_work_before_it_runs_its_agent(kit, monkeypatch):
    """Writing the tests is the task itself: nothing changed yet is no reason to skip."""
    monkeypatch.setattr(worker, "CODE_ONLY_ROLES", {TESTS})
    run(kit, kit.plan(TESTS, REVIEW, running=1))
    assert len(kit.runs) == 1 and "Übersprungen" not in kit.done[0].text


@pytest.mark.parametrize("before", [
    {"role": "quant", "kind": "advise"}, {"role": RELEASE}, {"role": IMPL, "status": "skipped"}, {"role": TESTS}])
def test_only_finished_implementation_work_lets_the_test_stage_be_skipped(kit, monkeypatch, before):
    monkeypatch.setattr(worker, "CODE_ONLY_ROLES", {TESTS})
    st = kit.plan(before["role"], TESTS, REVIEW, running=2)
    kit.stages[0].update(before)
    workspace.ensure(kit.ws, 7, ["app", "lib"])      # the task has its own worktree since stage 1
    run(kit, st)
    assert len(kit.runs) == 1


# ---- a deploy without a review before it (operations work) ----------------------------

def _leave(kit, repo="app", commit=False):
    ws = workspace.ensure(kit.ws, 7, ["app", "lib"])
    path = (ws or kit.ws.ws(7)) / repo
    (path / "a.py").write_text("x = 999\n")
    if commit:
        git(path, "commit", "-qam", "left by an advise stage")


def _deploy_after(kit, *before):
    st = kit.plan(*[b["role"] for b in before], RELEASE, REVIEW, running=len(before) + 1)
    for s, b in zip(kit.stages, before):
        s.update({"kind": "advise", "verdict": "pass", **b})
    run(kit, st)
    return (kit.live / "app" / "a.py").read_text()


@pytest.mark.parametrize("commit", [False, True])
def test_files_an_advise_stage_left_are_not_deployed_unseen(kit, commit):
    _leave(kit, commit=commit)
    assert _deploy_after(kit, {"role": "quant"}) == "x = 1\n"
    assert kit.runs == [] and "niemand geprüft" in kit.failed[0] and "nicht übernommen" in kit.failed[0]


@pytest.mark.parametrize("before", [{"role": REVIEW, "verdict": "fail"}, {"role": REVIEW, "status": "skipped"}])
def test_only_a_passed_review_releases_them(kit, before):
    _leave(kit)
    assert _deploy_after(kit, before) == "x = 1\n" and kit.runs == []


@pytest.mark.parametrize("later", [
    {"role": REVIEW, "verdict": "fail"}, {"role": "quant"}, {"role": "quant", "status": "failed"},
    {"role": "quant", "status": "skipped", "started_at": "2026-01-01T00:00:00"}])
def test_a_pass_is_outdated_once_something_ran_after_it(kit, later):
    _leave(kit)
    assert _deploy_after(kit, {"role": REVIEW}, later) == "x = 1\n"
    assert kit.runs == [] and "niemand geprüft" in kit.failed[0]


@pytest.mark.parametrize("later", [{"role": RELEASE}, {"role": "quant", "status": "skipped"}])
def test_a_pass_still_counts_after_a_deploy_or_a_stage_that_never_ran(kit, later):
    _leave(kit)
    assert _deploy_after(kit, {"role": REVIEW}, later) == "x = 999\n" and kit.failed == []


def test_a_deploy_with_nothing_to_apply_or_a_passed_review_runs(kit):
    workspace.ensure(kit.ws, 7, ["app", "lib"])
    assert _deploy_after(kit, {"role": "quant"}) == "x = 1\n" and len(kit.runs) == 1
    _leave(kit)
    assert _deploy_after(kit, {"role": "quant"}, {"role": REVIEW}) == "x = 999\n" and len(kit.runs) == 2


def test_a_paper_deploy_of_implemented_work_stays_possible(kit):
    _leave(kit)
    assert _deploy_after(kit, {"role": IMPL, "kind": "implement"}) == "x = 999\n" and kit.failed == []


# ---- the starting point -------------------------------------------------------------

def test_a_starting_point_that_cannot_be_compared_asks_before_the_agent(kit):
    kit.suite("echo 'FAILED t.py::x'; echo '1 failed in 1s'; exit 1")
    run(kit, kit.plan(IMPL, REVIEW))
    assert kit.runs == [] and '"needs_input"' in kit.done[0].text
    st = kit.plan(IMPL, REVIEW)
    st["pending_answer"] = f"Entscheidung des Users: {test_gate.REPAIR_OPTION}"
    run(kit, st)
    assert "repair these failures" in kit.runs[0]


def test_old_failures_do_not_stop_the_start(kit):
    kit.suite("echo 'FAILED t.py::x - boom'; echo '1 failed, 2 passed in 1s'; exit 1", selects=True)
    run(kit, kit.plan(IMPL, REVIEW))
    assert "not your job" in kit.runs[0] and any("t.py::x" in e for e in kit.events)


# ---- no verdict: measure again -----------------------------------------------------------

def test_measuring_again_needs_no_agent(kit):
    kit.agent = edits()
    kit.suite(GREEN)
    st = kit.plan(IMPL, REVIEW, RELEASE)
    run(kit, st)
    st.update(attempt=2, output=section(summary="erste Runde"),
              pending_answer=f"Entscheidung des Users: {stage_result.RETEST_OPTION}")
    run(kit, st)
    assert len(kit.runs) == 1 and "erste Runde" in kit.done[1].text
    assert kit.done[1].ev["suites"]["ran"] == ["app"]


def test_another_answer_goes_to_the_agent(kit):
    st = kit.plan(IMPL, REVIEW)
    st.update(attempt=2, output=section(), pending_answer="Nimm die Tests raus")
    run(kit, st)
    assert "Nimm die Tests raus" in kit.runs[0]


# ---- prompts -------------------------------------------------------------------------------

def test_prompts_say_who_runs_which_tests(kit):
    kit.agent = edits()
    run(kit, kit.plan(IMPL, REVIEW, RELEASE))
    assert "Run only the test files your change affects" in kit.runs[0] and "`app`" in kit.runs[0]
    kit.agent = lambda cwd: None
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=2))
    head = suites.git_head(kit.ws.ws(7) / "app")[:12]
    assert "Do not repeat a full suite" in kit.runs[1] and head in kit.runs[1] and "3 passed" in kit.runs[1]
    assert "ATTENTION" not in kit.runs[1]
    # the live branch moves on: the review gets another commit than the measured one
    (kit.live / "app" / "other.txt").write_text("o\n")
    git(kit.live / "app", "add", "-A")
    git(kit.live / "app", "commit", "-qm", "other")
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=2))
    assert "ATTENTION" in kit.runs[2]


def test_without_suites_the_prompts_stay_as_they_were(kit):
    kit.suite("")
    run(kit, kit.plan(IMPL, REVIEW))
    assert "Which tests you run" not in kit.runs[0]


# ---- the release stage ------------------------------------------------------------------------

def ready(kit):
    kit.agent = edits()
    run(kit, kit.plan(IMPL, REVIEW, RELEASE))
    kit.agent = lambda cwd: None


def test_a_release_applies_first_and_does_not_start_on_a_refusal(kit):
    ready(kit)
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=3))
    assert (kit.live / "app" / "new.cfg").exists() and len(kit.runs) == 2 and "suites" not in kit.done[-1].ev


def test_a_release_hears_of_services_it_leaves_behind(kit, monkeypatch):
    ready(kit)
    seen = {"web": {"why": "built from app", "old": True, "locked": False}, "jobs": {"why": "built from app", "old": True, "locked": False},
            "done": {"why": "built from app", "old": False, "locked": False}}
    asked = []
    monkeypatch.setattr(worker.release_watch, "services", lambda roots: {"web": {"image": "sha256:old"}})
    monkeypatch.setattr(worker.affected, "look", lambda files, roots, images: asked.append((files, images)) or seen)
    session = kit._session

    async def with_question(task, *, ask_again, **kw):
        kit.asked = ask_again(section(not_rolled_out={"jobs": "liest die Datei nicht"}))
        seen["web"]["old"] = kit.forgets
        kit.result = section(not_rolled_out={"jobs": "liest die Datei nicht"})
        return await session(task, **kw)
    monkeypatch.setattr(worker, "_run_agent_session", with_question)
    kit.forgets = True
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=3))
    files, images = asked[0]
    assert list(files) == ["app/new.cfg"] and images == {"web": "sha256:old"}
    assert "- `web`: built from app" in kit.runs[-1] and "- `jobs`" in kit.runs[-1] and "`done`" not in kit.runs[-1]
    assert "`web`" in kit.asked and "jobs" not in kit.asked
    left = kit.done[-1].ev["services"]
    assert left == {"old": {"web": "built from app"}, "said": {"jobs": "liest die Datei nicht"}, "locked": []}
    # The next attempt applies nothing new, and still knows what the task brought.
    kit.forgets = False
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=3))
    assert list(asked[-1][0]) == ["app/new.cfg"] and kit.done[-1].ev["services"]["old"] == {}


def test_what_comes_in_after_the_go_ahead_is_asked_about_again(kit, monkeypatch):
    """The user opened the locked bots for what the card named, not for what another task merged since."""
    ready(kit)
    commits = [{"repo": "app", "id": "a1", "subject": "Task #7 Stufe 1"}]
    looked = []
    monkeypatch.setattr(worker.affected, "along", lambda names, roots, here: looked.append(names) or {
        "commits": list(commits), "since": "2026-12-29T20:46:58+00:00", "unknown": []})
    monkeypatch.setattr(worker.affected, "look", lambda *a: {})
    kit.result = section("needs_input", questions=["Darf ich?"], unlock=["demo-live-a"])
    stage = kit.plan(IMPL, REVIEW, RELEASE, running=3)
    run(kit, stage)
    assert kit.done[-1].ev["along"]["commits"] == commits and looked == [["demo-live-a"]]
    runs, kit.result = len(kit.runs), section()
    opened = {**stage, "status": "running", "pending_answer": "Freigeben: demo-live-a", "unlocked": ["demo-live-a"], "session_id": "s1"}
    commits.append({"repo": "app", "id": "b2", "subject": "Task #8 Stufe 1"})
    asyncio.run(worker.stage_one(kit.task, opened))
    res = worker.stage_result.parse_stage_result(kit.done[-1].text)
    assert len(kit.runs) == runs                              # no agent had the open lock
    assert res.verdict == "needs_input" and res.unlock == ["demo-live-a"] and "Task #8" in res.background and "Task #7" not in res.background
    assert [c["id"] for c in kit.done[-1].ev["along"]["commits"]] == ["a1", "b2"]
    asyncio.run(worker.stage_one(kit.task, opened))           # the second yes was for both
    assert len(kit.runs) == runs + 1 and worker.stage_result.parse_stage_result(kit.done[-1].text).verdict == "pass"


@pytest.mark.parametrize("broken", ["not told", "unreadable"])
def test_without_a_list_the_opened_release_goes_on(kit, monkeypatch, broken):
    ready(kit)
    monkeypatch.setattr(worker.affected, "look", lambda *a: {})

    def along(*a):
        raise RuntimeError("no docker")
    monkeypatch.setattr(worker.affected, "along", along)
    stage = kit.plan(IMPL, REVIEW, RELEASE, running=3)
    if broken == "unreadable":
        kit.result = section("needs_input", questions=["?"], unlock=["demo-live-a"])
        run(kit, stage)
        assert kit.done[-1].ev["along"] == {"commits": [], "since": "", "unknown": ["demo-live-a"]}
        kit.result = section()
    runs = len(kit.runs)
    asyncio.run(worker.stage_one(kit.task, {**stage, "status": "running", "pending_answer": "Freigeben", "unlocked": ["demo-live-a"]}))
    assert len(kit.runs) == runs + 1


def test_a_failed_release_is_not_asked_about_services(kit, monkeypatch):
    monkeypatch.setattr(worker.affected, "look", lambda *a: {"web": {"why": "x", "old": True, "locked": False}})
    assert worker._ask_about_services(7, section("fail")) is None and worker._left_behind(7, section("needs_input")) == {}
    assert "`web`" in worker._ask_about_services(7, section())


@pytest.mark.parametrize("by", ["autopilot", None])
def test_a_merge_right_before_a_release_nobody_tapped_is_checked_again(kit, monkeypatch, by):
    monkeypatch.setattr(worker.release_watch, "begin", lambda *a: None)
    monkeypatch.setattr(worker.release_watch, "finish", lambda *a: {"ok": True, "text": "", "rolled_back": []})

    def writes(text):
        return lambda cwd: (Path(cwd) / "app" / "a.py").write_text(text)
    kit.agent = writes("x = 2\n")
    run(kit, kit.plan(IMPL, REVIEW, RELEASE))
    (kit.live / "app" / "a.py").write_text("x = 3\n")       # somebody else's change went live meanwhile
    git(kit.live / "app", "commit", "-qam", "live")

    def merge(cwd):
        if len(kit.runs) == 2:
            subprocess.run(["git", "merge", "main"], cwd=f"{cwd}/app", capture_output=True)
            writes("x = 5\n")(cwd)
            git(Path(cwd) / "app", "commit", "-qam", "both")
    kit.agent = merge
    run(kit, {**kit.plan(IMPL, REVIEW, RELEASE, running=3), "released_by": by})
    live = (kit.live / "app" / "a.py").read_text()
    if by:
        assert live == "x = 3\n" and len(kit.runs) == 2 and kit.failed == [f"{stage_result.MERGED_ANEW} app: a.py"]
        assert "+x = 5" in (kit.tmp / "control" / "worktrees" / "7.diff").read_text()      # what the web app looks at now
    else:
        assert live == "x = 5\n" and len(kit.runs) == 3 and kit.failed == []


@pytest.mark.parametrize("error, word", [(workspace.GitError("Konflikt"), "nicht übernommen"),
                                         (workspace.GitTimeout("git merge"), "unklar"), (KeyError("x"), "unklar")])
def test_a_release_that_cannot_apply_fails_without_an_agent(kit, monkeypatch, error, word):
    ready(kit)

    def boom(*a):
        raise error
    monkeypatch.setattr(worker, "_apply_branch", boom)
    run(kit, kit.plan(IMPL, REVIEW, RELEASE, running=3))
    assert len(kit.runs) == 1 and word in kit.failed[0]


def test_an_unknown_role_fails_the_stage(kit):
    run(kit, kit.plan("no-such-role"))
    assert "cannot load role" in kit.failed[0] and kit.runs == []


def test_the_stage_is_committed_and_left_out_files_are_named(kit):
    kit.agent = lambda cwd: (edits()(cwd), edits("key.pem")(cwd))
    run(kit, kit.plan(IMPL, REVIEW))
    assert "new.cfg" in git(kit.ws.ws(7) / "app", "show", "--name-only", "HEAD")
    assert any("key.pem" in e for e in kit.events)


# ---- delivering the result ------------------------------------------------------------------------

def post(kit, monkeypatch, *answers):
    seen = list(answers)

    def complete(*a):
        r = seen.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(kit.api, "stage_complete", complete)
    return worker._post_complete(7, 1, 1, "x", {}), seen


def test_a_result_survives_a_web_app_restart(kit, monkeypatch):
    Err = worker.tasks_api.TasksApiError
    assert post(kit, monkeypatch, Err("connection failed"), Err("502", 502), {"id": 7}) == ({"id": 7}, [])
    # the first try arrived, only its answer was lost
    assert post(kit, monkeypatch, TimeoutError(), Err("409 stale", 409)) == (None, [])
    with pytest.raises(Err):                                   # a real refusal stays one
        post(kit, monkeypatch, Err("409 stale", 409))
    with pytest.raises(Err):
        post(kit, monkeypatch, Err("a"), Err("b"), Err("c"))


# ---- cut off by a restart -------------------------------------------------------

def cut(kit, *roles, running=1, **over):
    stage = kit.plan(*roles, running=running)
    stage.update(session_id="s1", session_backend="claude", session_attempt=1, session_cuts=0, **over)
    return stage


def test_a_cut_off_stage_goes_on_in_its_session(kit):
    run(kit, cut(kit, IMPL))
    assert kit.resumed == ["s1"]
    assert "was interrupted" in kit.runs[0] and "--filter name=task-7-" in kit.runs[0] and "/tmp" in kit.runs[0]
    assert "has just checked again" not in kit.runs[0] and any("derselben Sitzung" in e for e in kit.events)


def test_the_last_answer_is_quoted_not_given_again(kit):
    run(kit, cut(kit, IMPL, pending_answer="Ja, Variante B"))
    assert kit.resumed == ["s1"] and "You may already have acted on it" in kit.runs[0] and "Variante B" in kit.runs[0]


@pytest.mark.parametrize("over", [dict(session_attempt=0), dict(session_attempt=None)])
def test_a_retry_does_not_go_on_in_the_old_session(kit, over):
    stage = cut(kit, IMPL)
    stage.update(over)
    run(kit, stage)
    assert kit.resumed == [None] and "interrupted" not in kit.runs[0]


@pytest.mark.parametrize("case", ["cap", "codex", "final review"])
def test_new_agent_with_the_warning(kit, case):
    stage = cut(kit, IMPL, REVIEW, running=2) if case == "final review" else cut(kit, IMPL)
    stage.update({"cap": {"session_cuts": worker.MAX_CUT_RESUMES}, "codex": {"session_backend": "codex"}}.get(case, {}))
    run(kit, stage)
    assert kit.resumed == [None] and "You are a new agent without its memory" in kit.runs[0]


def test_an_answer_goes_on_as_before(kit):
    stage = cut(kit, IMPL, pending_answer="Ja")
    stage.update(attempt=2)                      # the answer started the next attempt
    run(kit, stage)
    assert kit.resumed == ["s1"] and "interrupted" not in kit.runs[0]


@pytest.mark.parametrize("answer", ["", "Variante B"])
def test_a_dead_session_starts_a_new_agent_once(kit, answer):
    kit.dead = True
    run(kit, cut(kit, IMPL, pending_answer=answer))
    assert kit.resumed == ["s1", None] and len(kit.done) == 1 and not kit.failed
    assert "You are a new agent" in kit.runs[1] and answer in kit.runs[1]
    assert kit.runs[1].count("Test") >= kit.runs[0].count("Test")    # the additions came along


def test_a_waiting_stage_commits_nothing_yet(kit, monkeypatch):
    made = []
    monkeypatch.setattr(workspace, "commit", lambda *a: made.append(a) or [])
    kit.agent, kit.result = edits(), section("wait", wait_until="2099-01-01T10:00")
    run(kit, kit.plan(IMPL, REVIEW))
    assert not made
    kit.result = section()
    run(kit, kit.plan(IMPL, REVIEW))
    assert made


def test_the_report_names_what_must_not_be_cut_off(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(worker.monitor_control, "CONTROL_DIR", tmp_path)
    slots = [worker._claim_stage_slot({"id": i, "repos": ["app"]}, {"seq": 1, "role": r, "kind": "implement"})
             for i, r in ((7, IMPL), (8, RELEASE))]
    try:
        worker._write_in_flight()
        d = json.loads((tmp_path / "in-flight.json").read_text())
        assert (d["work"], d["careful"], d["tasks"]) == (2, 1, [[7, IMPL], [8, RELEASE]])
    finally:
        for i, r, s in ((7, IMPL, slots[0]), (8, RELEASE, slots[1])):
            worker._release_stage_slot({"id": i}, {"seq": 1, "role": r}, *s)
    worker._write_in_flight()
    d = json.loads((tmp_path / "in-flight.json").read_text())
    assert (d["work"], d["careful"], d["tasks"]) == (0, 0, [])
