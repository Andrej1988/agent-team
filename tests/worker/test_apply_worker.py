""""Übernehmen" as the user sees it (worker._handle_apply): every end has a
message, with buttons, that says no more than is known."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytest.importorskip("claude_agent_sdk")  # chat/worker image only
from agent_team.worker import test_gate, worker, workspace  # noqa: E402

from stage_kit import Kit  # noqa: E402
from test_workspace import ENV, git  # noqa: E402


@pytest.fixture()
def kit(tmp_path, monkeypatch):
    k = Kit(tmp_path, monkeypatch)
    monkeypatch.setattr(worker, "_applying", {7})
    return k


def change(kit, name="new.py", repo="app", text="x = 1\n"):
    ws = workspace.ensure(kit.ws, 7, ["app", "lib"])
    (ws / repo / name).write_text(text)
    workspace.commit(kit.ws, 7, "work", ENV)


def apply(kit):
    worker._handle_apply(7)
    assert 7 not in worker._applying
    return kit.notes[-1]


def live(kit, name="new.py", repo="app"):
    return (kit.live / repo / name).exists()


def test_green_lands_and_offers_the_deploy(kit):
    change(kit)
    n = apply(kit)
    assert live(kit) and n.title == "⇢ Übernommen" and n.buttons == ["deploy", "archive"]
    st = test_gate.read_state(kit.ws, 7)
    assert st["applied"] and st["deploy_repos"] == ["app"]


def test_docs_only_needs_no_suite_and_no_deploy(kit):
    change(kit, "notes.md")
    assert apply(kit).buttons == ["archive"] and kit.suite_runs() == 0


def test_what_ever_needed_a_deploy_is_remembered(kit):
    known = lambda: test_gate.read_state(kit.ws, 7)["deploy_all"]  # noqa: E731
    change(kit, "notes.md")
    apply(kit)
    assert known() == []
    change(kit)
    apply(kit)
    assert known() == ["app"]
    change(kit, "more.md")
    apply(kit)
    assert test_gate.read_state(kit.ws, 7)["deploy_repos"] == [] and known() == ["app"]


def test_what_a_failed_apply_moved_is_remembered(kit, monkeypatch):
    change(kit)

    def boom(*a, **k):
        raise workspace.GitError("lib refused")
    monkeypatch.setattr(workspace, "apply", boom)
    apply(kit)
    assert test_gate.read_state(kit.ws, 7)["deploy_all"] == ["app"]


def test_applied_before_it_was_remembered_stays_unknown(kit):
    change(kit, "notes.md")
    test_gate.save(kit.ws, 7, applied=["app → main x"])
    apply(kit)
    assert test_gate.read_state(kit.ws, 7)["deploy_all"] is None


def test_nothing_to_apply(kit):
    workspace.ensure(kit.ws, 7, ["app"])
    assert apply(kit).title == "Nichts zu übernehmen"


def test_red_after_the_rebase_leaves_the_live_checkout_alone(kit):
    kit.suite("[ ! -e other.py ] && echo '1 passed in 1s' || { echo 'FAILED t.py::x'; echo '1 failed in 1s'; exit 1; }")
    change(kit)
    (kit.live / "app" / "other.py").write_text("o = 1\n")
    git(kit.live / "app", "add", "-A")
    git(kit.live / "app", "commit", "-qm", "other")
    n = apply(kit)
    assert not live(kit) and "Tests rot" in n.title and "t.py::x" in n.text and n.buttons == ["askfix", "apply"]


def test_no_verdict_is_told_as_such(kit):
    kit.suite("exit 125")
    change(kit)
    n = apply(kit)
    assert not live(kit) and "ohne Ergebnis" in n.title and "kein Testfehler" in n.text
    assert n.buttons == ["apply", "askfix"]
    assert any("von selbst wiederholt" in m.text for m in kit.notes[:-1])
    failed = lambda: test_gate.read_state(kit.ws, 7).get("apply_failed")  # noqa: E731
    assert failed()["kind"] == "unmeasured" and failed()["at"]     # what the autopilot may repeat
    kit.suite("exit 0")
    apply(kit)
    assert live(kit) and failed() is None


def test_red_tests_are_not_noted_as_cut_off(kit):
    kit.suite("echo 'FAILED t.py::x - boom'; echo '1 failed'; exit 1")
    change(kit)
    apply(kit)
    assert not live(kit) and not test_gate.read_state(kit.ws, 7).get("apply_failed")


def test_the_same_time_limit_twice_goes_to_the_lead_first(kit):
    kit.suite("sleep 30", limit=2)
    change(kit)
    n = apply(kit)
    assert not live(kit) and "Zweimal dasselbe Zeitlimit" in n.text and n.buttons == ["askfix", "apply"]


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("git", 300), KeyError("x"), OSError("disk full"),
                                   workspace.GitTimeout("git merge: abgebrochen")])
def test_an_unexpected_error_is_told_and_claims_nothing(kit, monkeypatch, error):
    def boom(*a):
        raise error
    monkeypatch.setattr(worker, "_apply_branch", boom)
    n = apply(kit)
    assert "unklar" in n.title and "unverändert" not in n.text and n.buttons == ["askfix", "apply"]


def test_a_second_repo_refused_names_the_first_and_a_second_tap_finishes(kit):
    change(kit)
    change(kit, "b.py", "lib", "y = 2\n")
    (kit.live / "lib" / "b.py").write_text("y = 'local'\n")
    n = apply(kit)
    assert live(kit) and "bereits übernommen: app" in n.text and "fehlgeschlagen" in n.title
    git(kit.live / "lib", "checkout", "--", "b.py")
    assert apply(kit).title == "⇢ Übernommen"
    assert (kit.live / "lib" / "b.py").read_text() == "y = 2\n"


def test_git_cut_off_while_landing_is_unclear_not_unchanged(kit, monkeypatch):
    change(kit)
    real = subprocess.run

    def run(cmd, *a, **kw):
        if "--ff-only" in cmd:
            raise subprocess.TimeoutExpired(cmd, 300)
        return real(cmd, *a, **kw)
    monkeypatch.setattr(workspace.subprocess, "run", run)
    n = apply(kit)
    assert "unklar" in n.title and "Stand dieses Repos unklar" in n.text


def test_an_applied_branch_is_never_reported_as_failed(kit, monkeypatch):
    change(kit)

    def boom(*a, **k):
        raise workspace.GitError("state")
    monkeypatch.setattr(workspace, "write_state", boom)
    assert apply(kit).title == "⇢ Übernommen" and test_gate.read_state(kit.ws, 7)["applied"]


def test_pull_request_mode(kit, monkeypatch):
    monkeypatch.setattr(workspace, "APPLY_MODE", "pr")
    seen = {}

    def publish(lay, tid, title, body, env, check=None):
        seen.update(title=title, check=check)
        return ["app → https://example.invalid/pr/1"]
    monkeypatch.setattr(workspace, "publish_pr", publish)
    change(kit)
    n = apply(kit)
    assert n.title == "⇢ Draft-PR bereit" and seen["title"] == "Aufgabe" and seen["check"]


# ---- cut off by a restart ------------------------------------------------------

def test_a_finished_apply_leaves_no_marker(kit, monkeypatch):
    change(kit)
    seen = []
    real = worker._apply_branch
    monkeypatch.setattr(worker, "_apply_branch", lambda *a: (seen.append(worker._apply_marker(7).exists()), real(*a))[1])
    apply(kit)
    assert seen == [True] and live(kit) and not worker._apply_marker(7).exists()


def test_a_cut_off_apply_is_reported_until_the_message_arrives_and_never_resumed(kit, monkeypatch):
    change(kit)
    answers, sent = [False, True], []
    monkeypatch.setattr(worker, "_applying", set())
    monkeypatch.setattr(worker, "_cut_off_tried", {})
    monkeypatch.setattr(worker, "_notify_task", lambda tid, title, text, b=None, once=False: sent.append((tid, title, b))
                        or answers.pop(0))
    worker._apply_marker(7).parent.mkdir(parents=True, exist_ok=True)
    worker._apply_marker(7).touch()
    worker._report_cut_off_applies()
    worker._report_cut_off_applies()                     # not every poll
    assert len(sent) == 1 and worker._apply_marker(7).exists()
    worker._cut_off_tried.clear()
    worker._report_cut_off_applies()
    assert not worker._apply_marker(7).exists() and not live(kit)
    assert sent[1][0] == 7 and "Neustart" in sent[1][1] and sent[1][2][0][0]["data"] == "apply:7"


def test_a_running_apply_is_not_reported(kit, monkeypatch):
    monkeypatch.setattr(worker, "_notify_task", lambda *a: pytest.fail("still running"))
    worker._apply_marker(7).parent.mkdir(parents=True, exist_ok=True)
    worker._apply_marker(7).touch()
    worker._report_cut_off_applies()


def test_what_is_in_flight_is_written_for_the_deployer(kit, monkeypatch, tmp_path):
    import json
    monkeypatch.setattr(worker.monitor_control, "CONTROL_DIR", tmp_path)
    monkeypatch.setattr(worker, "_in_flight_stage_tasks", {3})
    monkeypatch.setattr(worker.suites, "active", lambda: 2)
    worker._write_in_flight()
    got = json.loads((tmp_path / "in-flight.json").read_text())
    assert (got["work"], got["suites"]) == (2, 2) and got["at"] > 1e9      # stage 3 and the apply of 7


def test_odd_files_in_the_control_dir_stop_nothing(kit, monkeypatch):
    """Stage agents can write there."""
    d = worker._apply_marker(7).parent
    (d / "7.applying").mkdir(parents=True)
    (d / "\u00b2.applying").touch()
    monkeypatch.setattr(worker, "_applying", set())
    monkeypatch.setattr(worker, "_notify_task", lambda *a: pytest.fail("no apply was cut off"))
    worker._report_cut_off_applies()
    worker._applying.add(7)
    monkeypatch.setattr(worker, "_notify_task", kit._notify)
    change(kit)
    assert apply(kit).title == "⇢ Übernommen"


# ---- a conflict with the live branch -------------------------------------------

def both_append(kit):
    """The task and the live branch both changed the same line of a.py."""
    change(kit, "a.py", text="x = 1\ntask = 1\n")
    (kit.live / "app" / "a.py").write_text("x = 1\nlive = 1\n")
    git(kit.live / "app", "commit", "-qam", "live")
    kit.plan("implementation-engineer", "reviewer", running=2)


def merge(cwd, text, commit=True):
    p = Path(cwd) / "app"
    subprocess.run(["git", "merge", "-q", "main"], cwd=p, capture_output=True)
    if text is not None:
        (p / "a.py").write_text(text)
    if commit:
        git(p, "commit", "-qam", "merge")


BOTH = "x = 1\nlive = 1\ntask = 1\n"


def test_a_conflict_is_resolved_tested_and_lands(kit):
    both_append(kit)
    kit.agent = lambda cwd: merge(cwd, BOTH)
    n = apply(kit)
    assert n.title == "⇢ Übernommen" and (kit.live / "app" / "a.py").read_text() == BOTH
    assert len(kit.runs) == 1 and kit.suite_runs() == 1
    assert [m.title for m in kit.notes[:2]] == ["⚠️ Konflikt mit dem Live-Branch",
                                               "✓ Konflikt mit dem Live-Branch aufgelöst"]


def test_a_resolved_conflict_with_red_tests_does_not_land(kit):
    both_append(kit)
    kit.suite("grep -q live {repo}/a.py && { echo 'FAILED t.py::x - boom'; echo '1 failed'; exit 1; }; echo '1 passed'")
    kit.agent = lambda cwd: merge(cwd, BOTH)
    n = apply(kit)
    assert "Tests rot" in n.title and "task" not in (kit.live / "app" / "a.py").read_text()


@pytest.mark.parametrize("commit", [True, False])
def test_conflict_markers_are_never_taken_for_a_solution(kit, commit):
    both_append(kit)
    kit.agent = lambda cwd: merge(cwd, None, commit)
    n = apply(kit)
    assert "fehlgeschlagen" in n.title and "nicht aufgelöst" in n.text and "unverändert" in n.text
    assert n.buttons == ["askfix", "apply"] and kit.suite_runs() == 0
    assert "<<<<" not in (kit.ws.ws(7) / "app" / "a.py").read_text()
    kit.agent = lambda cwd: merge(cwd, BOTH)          # the next tap starts from a clean branch
    assert apply(kit).title == "⇢ Übernommen" and (kit.live / "app" / "a.py").read_text() == BOTH


def test_a_merge_cut_off_by_a_restart_is_not_committed(kit):
    both_append(kit)
    merge(kit.ws.ws(7), None, commit=False)
    kit.agent = lambda cwd: merge(cwd, BOTH)
    assert apply(kit).title == "⇢ Übernommen" and (kit.live / "app" / "a.py").read_text() == BOTH


def test_an_agent_that_does_nothing_leaves_everything_as_it_was(kit):
    both_append(kit)
    n = apply(kit)
    assert "nicht aufgelöst" in n.text and len(kit.runs) == 1 and "task" not in (kit.live / "app" / "a.py").read_text()


def test_a_crash_while_resolving_is_not_called_unclear(kit, monkeypatch):
    both_append(kit)

    async def boom(*a, **k):
        raise RuntimeError("sdk")
    monkeypatch.setattr(worker, "_run_agent_session", boom)
    n = apply(kit)
    assert "fehlgeschlagen" in n.title and "unverändert" in n.text


def test_the_marker_says_what_the_apply_does(kit, monkeypatch):
    marker, seen = worker._apply_marker(7), []
    real = worker._notify_task

    def note(tid, title, *a, **k):
        if title == "🧪 Normaler Testlauf vor dem Übernehmen":
            seen.append(marker.read_text())
        return real(tid, title, *a, **k)
    monkeypatch.setattr(worker, "_notify_task", note)
    change(kit)
    apply(kit)
    assert seen and set(seen) == {"tests"} and not marker.exists()


def test_the_marker_names_the_conflict(kit, monkeypatch):
    marker, seen, tries = worker._apply_marker(7), [], []

    def branch(tid, identity):
        tries.append(marker.read_text())
        if len(tries) == 1:
            raise workspace.Conflict("app")
        return []
    monkeypatch.setattr(worker, "_apply_branch", branch)
    monkeypatch.setattr(worker, "_resolve_for_apply", lambda *a: seen.append(marker.read_text()))
    apply(kit)
    assert seen == ["conflict"] and tries == ["", ""] and not marker.exists()


def test_a_release_stage_leaves_no_marker(kit, monkeypatch):
    monkeypatch.setattr(worker, "_applying", set())
    worker._apply_step(7, "tests")
    assert not worker._apply_marker(7).exists()
