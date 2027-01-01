"""Task worktrees: branch per task, commit per stage, apply = rebase + ff."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_team.worker import test_gate, workspace

pytestmark = pytest.mark.generic

ENV = {"GIT_AUTHOR_NAME": "Test Engineer", "GIT_AUTHOR_EMAIL": "te@agents.test",
       "GIT_COMMITTER_NAME": "Test Engineer", "GIT_COMMITTER_EMAIL": "te@agents.test"}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**ENV, "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(cwd)}).stdout


def make_repo(path: Path, files: dict[str, str], ignore: str = ".env\n") -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / ".gitignore").write_text(ignore)
    for k, v in files.items():
        (path / k).parent.mkdir(parents=True, exist_ok=True)
        (path / k).write_text(v)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return path


@pytest.fixture()
def system(tmp_path, monkeypatch):
    """Monorepo-like: the root is a folder of repos, not a repo."""
    main = tmp_path / "system"
    make_repo(main / "swing", {"a.py": "x = 1\n"})
    make_repo(main / "base", {"b.py": "y = 1\n"})
    (main / "swing" / ".env").write_text("SECRET=1\n")
    (main / "AGENTS.md").write_text("rules\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    return workspace.Layout(main, tmp_path / "wt" / "proj", tmp_path / "control")


def test_ensure_worktree_for_task_repos_links_for_the_rest(system):
    ws = workspace.ensure(system, 7, ["swing"])
    assert (ws / "swing" / ".git").is_file()
    assert git(ws / "swing", "branch", "--show-current").strip() == "task/7"
    assert (ws / "base").is_symlink() and (ws / "AGENTS.md").is_symlink()
    assert (ws / "swing" / ".env").read_text() == "SECRET=1\n"   # copied for tests
    # a repo added to the task later becomes a worktree
    workspace.ensure(system, 7, ["swing", "base"])
    assert not (ws / "base").is_symlink() and (ws / "base" / ".git").is_file()
    # idempotent
    assert workspace.ensure(system, 7, ["swing", "base"]) == ws


def test_commit_apply_cleanup(system):
    ws = workspace.ensure(system, 8, ["swing"])
    (ws / "swing" / "a.py").write_text("x = 2\n")
    (ws / "swing" / "leak.env").write_text("TOKEN=1\n")
    assert workspace.commit(system, 8, "Task #8 Stufe 1", ENV) == ["swing"]
    assert "leak.env" not in git(ws / "swing", "show", "--name-only", "HEAD")
    assert workspace.commit(system, 8, "nothing", ENV) == []
    # the live checkout is untouched until apply
    assert (system.main_root / "swing" / "a.py").read_text() == "x = 1\n"
    st = workspace.write_state(system, 8)
    assert st["pending"] and st["repos"]["swing"]["ahead"] == 1
    assert "x = 2" in system.state_path(8).with_suffix(".diff").read_text()

    # someone commits on main meanwhile + leaves unrelated uncommitted work
    (system.main_root / "swing" / "c.py").write_text("z = 1\n")
    git(system.main_root / "swing", "add", "c.py")
    git(system.main_root / "swing", "commit", "-q", "-m", "other")
    (system.main_root / "swing" / "wip.py").write_text("mine\n")

    out = workspace.apply(system, 8, ENV)
    assert out and out[0].startswith("swing → main")
    assert (system.main_root / "swing" / "a.py").read_text() == "x = 2\n"
    assert (system.main_root / "swing" / "wip.py").read_text() == "mine\n"   # left alone
    assert not workspace.state(system, 8)["pending"]

    workspace.cleanup(system, 8)
    assert not system.ws(8).exists()
    assert "task/8" not in git(system.main_root / "swing", "branch")   # merged → gone


def test_apply_conflict_leaves_live_checkout_alone(system):
    ws = workspace.ensure(system, 9, ["swing"])
    (ws / "swing" / "a.py").write_text("x = 'task'\n")
    workspace.commit(system, 9, "task", ENV)
    (system.main_root / "swing" / "a.py").write_text("x = 'live'\n")
    git(system.main_root / "swing", "commit", "-qam", "live")
    with pytest.raises(workspace.GitError, match="Konflikt"):
        workspace.apply(system, 9, ENV)
    assert (system.main_root / "swing" / "a.py").read_text() == "x = 'live'\n"
    assert workspace.state(system, 9)["pending"]   # branch still there, untouched


def test_apply_keeps_a_merge_that_resolved_the_conflict(system):
    """A stage resolved the conflict by merging the live branch into the task
    branch. Rebasing would replay the old commit and conflict again; apply
    sees the live branch is already in and just fast-forwards."""
    ws = workspace.ensure(system, 10, ["swing"])
    (ws / "swing" / "a.py").write_text("x = 'task'\n")
    workspace.commit(system, 10, "task", ENV)
    (system.main_root / "swing" / "a.py").write_text("x = 'live'\n")
    git(system.main_root / "swing", "commit", "-qam", "live")
    w = ws / "swing"
    subprocess.run(["git", "merge", "-q", "main"], cwd=w, capture_output=True,
                   env={**ENV, "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(w)})
    (w / "a.py").write_text("x = 'both'\n")
    git(w, "commit", "-qam", "resolve")
    out = workspace.apply(system, 10, ENV)
    assert out and (system.main_root / "swing" / "a.py").read_text() == "x = 'both'\n"


def test_apply_falls_back_to_a_clean_merge_when_the_rebase_conflicts(system):
    """An early commit conflicts, a later one undid it: the rebase stops, the
    merge of the final trees is clean."""
    ws = workspace.ensure(system, 11, ["swing"])
    (ws / "swing" / "a.py").write_text("x = 'try'\n")
    workspace.commit(system, 11, "try", ENV)
    (ws / "swing" / "a.py").write_text("x = 1\n")
    (ws / "swing" / "n.py").write_text("n = 1\n")
    workspace.commit(system, 11, "undo + new", ENV)
    (system.main_root / "swing" / "a.py").write_text("x = 'live'\n")
    git(system.main_root / "swing", "commit", "-qam", "live")
    assert workspace.apply(system, 11, ENV)
    assert (system.main_root / "swing" / "a.py").read_text() == "x = 'live'\n"
    assert (system.main_root / "swing" / "n.py").read_text() == "n = 1\n"


def test_apply_refuses_to_overwrite_local_changes(system):
    ws = workspace.ensure(system, 10, ["swing"])
    (ws / "swing" / "a.py").write_text("x = 3\n")
    workspace.commit(system, 10, "task", ENV)
    (system.main_root / "swing" / "a.py").write_text("x = 'uncommitted'\n")
    with pytest.raises(workspace.GitError, match="abgelehnt"):
        workspace.apply(system, 10, ENV)
    assert (system.main_root / "swing" / "a.py").read_text() == "x = 'uncommitted'\n"


def test_apply_sets_live_session_notes_aside(system):
    """A branch that untracks the session notes merges although the live copy
    is modified (agents rewrite it constantly); the live notes survive."""
    sw = system.main_root / "swing"
    (sw / ".claude").mkdir(exist_ok=True)
    (sw / ".claude" / "SESSION.md").write_text("alt\n")
    git(sw, "add", ".claude/SESSION.md")
    git(sw, "commit", "-qm", "notes")
    ws = workspace.ensure(system, 12, ["swing"])
    git(ws / "swing", "rm", "-q", "--cached", ".claude/SESSION.md")
    (ws / "swing" / ".gitignore").write_text(".claude/SESSION.md\n")
    workspace.commit(system, 12, "untrack notes", ENV)
    (sw / ".claude" / "SESSION.md").write_text("live, neu\n")       # an agent just wrote it
    assert workspace.apply(system, 12, ENV)
    assert (sw / ".claude" / "SESSION.md").read_text() == "live, neu\n"
    assert ".claude/SESSION.md" not in git(sw, "ls-files")


def test_closed_task_drops_branch(system):
    ws = workspace.ensure(system, 11, ["swing"])
    (ws / "swing" / "a.py").write_text("x = 4\n")
    workspace.commit(system, 11, "task", ENV)
    workspace.cleanup(system, 11, drop_branch=True)
    assert "task/11" not in git(system.main_root / "swing", "branch")
    assert workspace.task_ids(system) == []


def _registered(repo: Path) -> list[str]:
    return [ln[9:] for ln in git(repo, "worktree", "list", "--porcelain").splitlines() if ln.startswith("worktree ")]


def test_someone_elses_worktree_keeps_its_registration(system, tmp_path):
    """The worker's container does not see worktrees outside its folders; for
    git they look deleted. Creating, closing and testing tasks must not
    unregister them (``git worktree prune`` did)."""
    sw = system.main_root / "swing"
    foreign, sibling = tmp_path / "elsewhere" / "swing", tmp_path / "wt" / "proj-2" / "5" / "swing"
    for i, p in enumerate((foreign, sibling)):
        git(sw, "worktree", "add", "-q", "-b", f"other-{i}", str(p))
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    foreign.rename(hidden / "a")                   # not mounted: the folder is not there for us
    sibling.rename(hidden / "b")

    ws = workspace.ensure(system, 14, ["swing"])
    with test_gate._checkout(system, 14, "swing", "HEAD") as tmp:
        assert (tmp / "a.py").is_file()
    workspace.cleanup(system, 14, drop_branch=True)

    assert not ws.exists() and _registered(sw) == [str(sw), str(foreign), str(sibling)]
    (hidden / "a").rename(foreign)
    assert git(foreign, "status", "--porcelain") == ""             # still a working worktree


def test_own_worktree_whose_folder_is_gone_can_be_created_again(system):
    sw = system.main_root / "swing"
    for tid in (15, 16, 17):
        workspace.ensure(system, tid, ["swing"])
    git(sw, "worktree", "lock", str(system.ws(17) / "swing"))
    for tid in (15, 16, 17):
        shutil.rmtree(system.ws(tid))
    workspace.ensure(system, 15, ["swing"])
    # 15 is back, 16 forgotten, 17 locked: someone wants to keep it
    assert set(_registered(sw)) == {str(sw), str(system.ws(15) / "swing"), str(system.ws(17) / "swing")}


def test_a_relative_registration_is_understood(system):
    """git can write the paths relative (worktree.useRelativePaths)."""
    sw = system.main_root / "swing"
    ws = workspace.ensure(system, 18, ["swing"])
    reg, = (sw / ".git" / "worktrees").iterdir()
    (reg / "gitdir").write_text(os.path.relpath(ws / "swing" / ".git", reg) + "\n")
    workspace.forget_gone(system, sw)
    assert reg.is_dir()
    shutil.rmtree(ws)
    workspace.forget_gone(system, sw)
    assert not reg.exists()


def test_folder_without_worktrees_is_not_a_task(system):
    """Files a container wrote as root survive the cleanup; the leftover
    folder must not be swept (and its task number "cleaned") every round."""
    workspace.ensure(system, 13, ["swing"])
    assert workspace.task_ids(system) == [13]
    workspace.cleanup(system, 13)
    (system.ws(13) / "swing" / "logs").mkdir(parents=True)   # what root left behind
    (system.ws(13) / "swing" / "logs" / "run.log").write_text("x\n")
    assert workspace.task_ids(system) == []


def test_root_repo_project(tmp_path, monkeypatch):
    """Single-repo-like: the root is a repo, sub-repos are ignored in it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    main = make_repo(tmp_path / "shop", {"README.md": "root\n"}, ignore="/app/\n/data/\n.env\n")
    make_repo(main / "app", {"main.py": "print(1)\n"})
    make_repo(main / "data", {"d.py": "print(2)\n"})
    lay = workspace.Layout(main, tmp_path / "wt", tmp_path / "control")
    ws = workspace.ensure(lay, 3, ["app"])
    assert (ws / ".git").is_file() and (ws / "app" / ".git").is_file() and (ws / "data").is_symlink()
    (ws / "app" / "main.py").write_text("print(3)\n")
    (ws / "README.md").write_text("root 2\n")
    assert sorted(workspace.commit(lay, 3, "t", ENV)) == [".", "app"]
    # the link to the live data repo is never committed into the root repo
    assert "data" not in git(ws, "show", "--name-only", "HEAD").split()
    assert len(workspace.apply(lay, 3, ENV)) == 2
    assert (main / "app" / "main.py").read_text() == "print(3)\n"
    assert (main / "README.md").read_text() == "root 2\n"
    # "/data/" does not ignore the link, so the root always counts as dirty
    st = workspace.state(lay, 3)["repos"]
    assert st["."]["dirty"] and not st["."]["unsaved"] and not st["app"]["unsaved"]
    (ws / "new.md").write_text("x\n")
    assert workspace.state(lay, 3)["repos"]["."]["unsaved"]
    workspace.cleanup(lay, 3)
    assert not ws.exists()


def test_stage_env_points_host_root_vars_at_the_workspace(system, monkeypatch):
    monkeypatch.setenv("HOST_DEMO_ROOT", str(system.main_root))
    monkeypatch.setenv("WORKER_HOST_ROOT", str(system.main_root))
    env = workspace.stage_env(system, 5, {"GIT_AUTHOR_NAME": "x"})
    assert env["HOST_DEMO_ROOT"] == str(system.ws(5)) == env["AT_TASK_WORKSPACE"]
    assert "WORKER_HOST_ROOT" not in env and env["GIT_AUTHOR_NAME"] == "x"


def test_publish_pr_pushes_and_opens_a_draft(tmp_path, monkeypatch):
    """apply_mode pr: rebase on origin, push the task branch, `gh pr create
    --draft` once; a second call finds the PR instead of creating another."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    main = make_repo(tmp_path / "app", {"main.py": "print(1)\n"})
    git(main, "remote", "add", "origin", str(origin))
    git(main, "push", "-q", "origin", "main")
    git(main, "branch", "--set-upstream-to=origin/main")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "gh.log"
    (bin_dir / "gh").write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {calls}\n'
        'case "$1 $2" in\n'
        f'  "pr view") grep -q create {calls} && echo https://ghe.test/org/app/pull/7; exit 0;;\n'
        '  "pr create") echo https://ghe.test/org/app/pull/7;;\n'
        "esac\n")
    (bin_dir / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin:/usr/local/bin")
    lay = workspace.Layout(main, tmp_path / "wt", tmp_path / "control")
    ws = workspace.ensure(lay, 4, [])
    (ws / "main.py").write_text("print(2)\n")
    workspace.commit(lay, 4, "change", ENV)
    out = workspace.publish_pr(lay, 4, "Titel", "Text", ENV)
    assert out == [". → https://ghe.test/org/app/pull/7"]
    assert workspace.branch(4) in git(origin, "branch")
    assert "--draft" in calls.read_text()
    assert workspace.publish_pr(lay, 4, "Titel", "Text", ENV) == out
    assert calls.read_text().count("pr create") == 1
    assert (main / "main.py").read_text() == "print(1)\n"      # live checkout untouched


def test_isolate_repos_only_the_projects_repos(system):
    """A shared git folder (all of the user's repos): only the project's repos
    appear in the workspace — no links to the others, no root files."""
    make_repo(system.main_root / "frontend", {"app.ts": "x\n"})
    ws = workspace.ensure(system, 9, [], frozenset({"swing", "frontend"}))
    assert (ws / "swing" / ".git").is_file() and (ws / "frontend" / ".git").is_file()
    assert not (ws / "base").exists() and not (ws / "AGENTS.md").exists()
    ws = workspace.ensure(system, 10, ["frontend"], frozenset({"swing", "frontend"}))
    assert (ws / "frontend" / ".git").is_file() and (ws / "swing").is_symlink()   # the app's other repo, to read
    assert {name for name, _ in workspace.worktrees(system, 10)} == {"frontend"}


def test_task_workspace_shares_the_project_memory(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    main, ws = Path("/workspaces/shop"), tmp_path / "wt" / "shop" / "7"
    src = tmp_path / "cfg" / "projects" / "-workspaces-shop" / "memory"
    assert workspace.share_memory(ws, main) is False            # project has no memory yet
    src.mkdir(parents=True)
    (src / "MEMORY.md").write_text("- note\n")
    dst = tmp_path / "cfg" / "projects" / workspace._claude_key(ws) / "memory"
    dst.mkdir(parents=True)                                     # what Claude created, empty
    assert workspace.share_memory(ws, main) is True
    assert (dst / "MEMORY.md").read_text() == "- note\n"
    assert workspace.share_memory(ws, main) is True              # idempotent
    other = tmp_path / "wt" / "shop" / "8"
    own = tmp_path / "cfg" / "projects" / workspace._claude_key(other) / "memory"
    own.mkdir(parents=True)
    (own / "x.md").write_text("own notes\n")
    assert workspace.share_memory(other, main) is False          # never overwrites notes
    assert (own / "x.md").exists()


def test_sync_live_rebases_a_clean_branch_and_reports_conflicts(system):
    """Before the final review and the release the branch is brought up to
    date with the live branch; only real conflicts come back (#89)."""
    ws = workspace.ensure(system, 11, ["swing", "base"])
    (ws / "swing" / "a.py").write_text("x = 'task'\n")
    (ws / "base" / "new.py").write_text("n = 1\n")
    workspace.commit(system, 11, "task", ENV)
    # live moves on: conflicting in swing, unrelated in base
    (system.main_root / "swing" / "a.py").write_text("x = 'live'\n")
    git(system.main_root / "swing", "commit", "-qam", "live")
    (system.main_root / "base" / "other.py").write_text("o = 1\n")
    git(system.main_root / "base", "add", "other.py")
    git(system.main_root / "base", "commit", "-qm", "live base")

    out = workspace.sync_live(system, 11, ENV)
    assert [(c["repo"], c["base"], c["files"]) for c in out] == [("swing", "main", ["a.py"])]
    # base was rebased: contains the live commit, task commit on top
    assert (ws / "base" / "other.py").exists() and (ws / "base" / "new.py").exists()
    assert git(ws / "swing", "status", "--porcelain").strip() == ""   # no half-done rebase left

    # an agent merges and resolves → nothing left, apply just fast-forwards
    w = ws / "swing"
    subprocess.run(["git", "merge", "-q", "main"], cwd=w, capture_output=True,
                   env={**ENV, "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(w)})
    (w / "a.py").write_text("x = 'both'\n")
    git(w, "commit", "-qam", "resolve")
    assert workspace.sync_live(system, 11, ENV) == []
    workspace.apply(system, 11, ENV)
    assert (system.main_root / "swing" / "a.py").read_text() == "x = 'both'\n"


def test_apply_survives_a_live_branch_that_moves_during_the_check(system):
    # Two releases at once: the other one lands while this one's suites run.
    ws = workspace.ensure(system, 20, ["swing"])
    (ws / "swing" / "a.py").write_text("x = 2\n")
    workspace.commit(system, 20, "Task #20", ENV)
    calls = []

    def check(todo):
        calls.append([k for k, _ in todo])
        if len(calls) == 1:
            (system.main_root / "swing" / "c.py").write_text("z = 1\n")
            git(system.main_root / "swing", "add", "c.py")
            git(system.main_root / "swing", "commit", "-q", "-m", "other release")

    out = workspace.apply(system, 20, ENV, check=check)
    assert out and out[0].startswith("swing → main") and len(calls) == 2
    assert (system.main_root / "swing" / "a.py").read_text() == "x = 2\n"
    assert (system.main_root / "swing" / "c.py").exists()


def test_apply_gives_up_when_the_live_branch_never_stands_still(system):
    ws = workspace.ensure(system, 21, ["swing"])
    (ws / "swing" / "a.py").write_text("x = 2\n")
    workspace.commit(system, 21, "Task #21", ENV)
    n = []

    def check(todo):
        n.append(1)
        (system.main_root / "swing" / f"c{len(n)}.py").write_text("z = 1\n")
        git(system.main_root / "swing", "add", "-A")
        git(system.main_root / "swing", "commit", "-q", "-m", "other")

    with pytest.raises(workspace.GitError, match="mehrfach geändert"):
        workspace.apply(system, 21, ENV, check=check)
    assert (system.main_root / "swing" / "a.py").read_text() == "x = 1\n"


def test_state_and_diff_survive_bytes_that_are_not_utf8(system):
    # A PDF git takes for text put raw bytes into the patch: the stage's
    # commit was reported as failed and the diff in the app went stale.
    ws = workspace.ensure(system, 22, ["swing"])
    (ws / "swing" / "scan.pdf").write_bytes(b"%PDF-1.4\nstream \x89\xfe\xff end\n")
    assert workspace.commit(system, 22, "Task #22", ENV) == ["swing"]
    assert workspace.write_state(system, 22)["pending"]
    assert "scan.pdf" in system.state_path(22).with_suffix(".diff").read_text()


def test_new_internet_addresses_of_a_branch(system):
    swing = system.main_root / "swing"
    (swing / "old.py").write_text('A = "https://www.known.de/x"\nB = r"media\\.known\\.de/y"\n')
    (swing / "notes.md").write_text("never use banned.de\n")
    git(swing, "add", "-A")
    git(swing, "commit", "-qm", "sources")
    tree = workspace.ensure(system, 5, ["swing"]) / "swing"
    (tree / "old.py").write_text('A = "https://www.known.de/z"\nB = "https://media.known.de/z"\nC = "https://banned.de/a"  # see hint.de\n')
    (tree / "README.md").write_text("https://readme.de\n")
    (tree / "tests").mkdir()
    (tree / "tests" / "test_x.py").write_text('U = "https://fixture.de"\n')
    workspace.commit(system, 5, "x", ENV)
    st = workspace.write_state(system, 5)
    assert st["repos"]["swing"]["new_hosts"] == [["banned.de", "old.py"]]
    assert workspace.read_state(system, 5)["repos"]["swing"]["new_hosts"] == [["banned.de", "old.py"]]


def test_done_cleanup_keeps_a_worktree_with_unsaved_work(system):
    """Done task: `force=False` keeps a worktree with untracked or changed
    files (and its branch); ignored files such as caches do not block."""
    ws = workspace.ensure(system, 21, ["swing"])
    (ws / "swing" / "new.py").write_text("unsaved\n")
    assert workspace.cleanup(system, 21, force=False) is False
    assert (ws / "swing" / "new.py").exists() and workspace.task_ids(system) == [21]
    (ws / "swing" / "new.py").unlink()
    (ws / "swing" / ".env").write_text("ignored\n")
    assert workspace.cleanup(system, 21, force=False) is True
    assert not ws.exists() and workspace.task_ids(system) == []


def test_cleanup_takes_the_comparison_folder_of_a_worker_that_died(system):
    """It holds a copy of the .env files, which must not outlive the task."""
    workspace.ensure(system, 7, ["swing"])
    main = system.main_root / "swing"
    left, others = system.wt_root / ".vorher-7-swing", system.wt_root / ".vorher-70-swing"
    for p in (left, others):
        git(main, "worktree", "add", "--quiet", "--detach", str(p), "main")
        (p / ".env").write_text("SECRET=1\n")
    assert workspace.cleanup(system, 7) is True
    assert not left.exists() and (others / ".env").exists()
    assert ".vorher-7-" not in git(main, "worktree", "list")


def _second_worktree(system, task: int, *args: str) -> Path:
    """What a stage does for a second branch of a repo: a worktree of its own name."""
    ws = workspace.ensure(system, task, ["swing"])
    git(system.main_root / "swing", "worktree", "add", "-q", *args, str(ws / "swing-other"))
    return ws


def test_done_cleanup_removes_a_second_worktree_but_keeps_its_branch(system):
    ws = _second_worktree(system, 30, "-b", "task/30-other")
    (ws / "swing-other" / "a.py").write_text("x = 9\n")
    git(ws / "swing-other", "commit", "-qam", "not taken over")
    (ws / "scratch").mkdir()
    (ws / "scratch" / "big.bin").write_text("data")
    assert workspace.cleanup(system, 30, force=False) is True
    assert not ws.exists() and workspace.task_ids(system) == []
    main = system.main_root / "swing"
    assert git(main, "worktree", "list").count("\n") == 1
    assert "not taken over" in git(main, "log", "-1", "--format=%s", "task/30-other")
    assert git(main, "branch", "--list", "task/30").strip() == ""


def test_done_cleanup_keeps_a_second_worktree_with_unsaved_work_or_loose_commits(system):
    ws = _second_worktree(system, 31, "-b", "task/31-other")
    (ws / "swing-other" / "a.py").write_text("x = 9\n")
    assert workspace.cleanup(system, 31, force=False) is False
    assert (ws / "swing-other" / "a.py").read_text() == "x = 9\n"
    ws = _second_worktree(system, 32, "--detach")
    (ws / "swing-other" / "a.py").write_text("x = 9\n")
    git(ws / "swing-other", "commit", "-qam", "on no branch")
    assert workspace.cleanup(system, 32, force=False) is False
    assert (ws / "swing-other").is_dir()


def test_closed_task_goes_with_a_second_worktree(system):
    ws = _second_worktree(system, 33, "-b", "task/33-other")
    (ws / "swing-other" / "new.py").write_text("z = 1\n")
    assert workspace.cleanup(system, 33, drop_branch=True) is True
    assert not ws.exists()
    assert git(system.main_root / "swing", "worktree", "list").count("\n") == 1


def test_done_cleanup_root_repo_with_sub_worktrees(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    main = make_repo(tmp_path / "shop", {"README.md": "root\n"}, ignore="/app/\n/data/\n.env\n")
    make_repo(main / "app", {"main.py": "print(1)\n"})
    make_repo(main / "data", {"d.py": "print(2)\n"})
    lay = workspace.Layout(main, tmp_path / "wt", tmp_path / "control")
    ws = workspace.ensure(lay, 4, ["app"])
    assert workspace.cleanup(lay, 4, force=False) is True
    assert not ws.exists()


# ---- templates such as .env.example and what the secret filter leaves out ----

def _with_template(system) -> None:
    repo = system.main_root / "swing"
    (repo / ".env.example").write_text("# settings\nTOKEN=\n")
    (repo / ".env.local").write_text("MODE=dev\n")
    git(repo, "add", "-f", ".env.example", ".env.local")
    git(repo, "commit", "-q", "-m", "templates")


def test_commit_takes_tracked_env_example_with_comments_and_empty_values(system):
    _with_template(system)
    ws = workspace.ensure(system, 20, ["swing"])
    (ws / "swing" / ".env.example").write_text("# settings\nTOKEN=\n\n# new switch, default on\n#FEATURE=1\nFEATURE_MAX=\n")
    assert workspace.commit(system, 20, "Task #20 Stufe 1", ENV) == ["swing"]
    assert ".env.example" in git(ws / "swing", "show", "--name-only", "HEAD")
    assert workspace.left_out(system, 20) == []
    assert git(ws / "swing", "status", "--porcelain").strip() == ""


def test_commit_leaves_env_example_with_a_value_out_and_reports_it(system, caplog):
    _with_template(system)
    ws = workspace.ensure(system, 21, ["swing"])
    (ws / "swing" / "a.py").write_text("x = 2\n")
    (ws / "swing" / ".env.example").write_text("# settings\nTOKEN=abc123\n")
    with caplog.at_level("WARNING", logger="agent-team"):
        assert workspace.commit(system, 21, "Task #21 Stufe 1", ENV) == ["swing"]
    assert ".env.example" not in git(ws / "swing", "show", "--name-only", "HEAD")
    assert workspace.left_out(system, 21) == ["swing/.env.example"]
    assert "swing/.env.example" in caplog.text
    # only left-out files changed: no commit, still reported
    assert workspace.commit(system, 21, "nothing", ENV) == []
    assert workspace.left_out(system, 21) == ["swing/.env.example"]
    # the change is kept: a done task's worktree is not cleaned away with it
    assert workspace.cleanup(system, 21, force=False) is False


def test_commit_leaves_env_example_out_when_a_comment_holds_a_real_env_value(system):
    _with_template(system)
    ws = workspace.ensure(system, 22, ["swing"])
    (ws / "swing" / ".env").write_text("API_KEY='sk-live-0123456789'\nSHORT=1\n")
    (ws / "swing" / ".env.example").write_text("# settings\nTOKEN=\n# e.g. sk-live-0123456789\n")
    assert workspace.commit(system, 22, "Task #22 Stufe 1", ENV) == []
    assert workspace.left_out(system, 22) == ["swing/.env.example"]
    # a short real value ("1") does not block a harmless comment
    (ws / "swing" / ".env.example").write_text("# settings\nTOKEN=\n#FEATURE=1\n")
    assert workspace.commit(system, 22, "Task #22 Stufe 2", ENV) == ["swing"]


def test_commit_leaves_new_templates_and_other_env_files_out(system):
    _with_template(system)
    ws = workspace.ensure(system, 23, ["swing"])
    (ws / "swing" / "sub").mkdir()
    (ws / "swing" / "sub" / ".env.example").write_text("# new template\nTOKEN=\n")   # not in HEAD yet
    (ws / "swing" / ".env.local").write_text("MODE=dev\n# note\n")                   # tracked, not a template
    assert workspace.commit(system, 23, "Task #23 Stufe 1", ENV) == []
    assert workspace.left_out(system, 23) == ["swing/.env.local", "swing/sub/.env.example"]
    # the ignored copy of the live .env is nobody's change
    assert (ws / "swing" / ".env").exists()


def test_prompt_section_names_left_out_files(system):
    _with_template(system)
    ws = workspace.ensure(system, 24, ["swing"])
    assert "left out" not in workspace.prompt_section(system, 24).lower().split("secrets")[-1]
    (ws / "swing" / ".env.example").write_text("# settings\nTOKEN=abc123\n")
    text = workspace.prompt_section(system, 24)
    assert "`swing/.env.example`" in text
    assert "not a reason to fail" in text
