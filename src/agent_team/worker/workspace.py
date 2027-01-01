"""Task worktrees: every started task works on its own branch ``task/<id>``
in its own folder, never in the live checkout.

Layout (host paths, mounted 1:1 into the worker so ``docker run -v`` from a
stage and the worktrees' ``.git`` pointers work on both sides)::

    WORKER_HOST_ROOT      /home/user/git/system             live checkout
    WORKER_WORKTREE_ROOT  /home/user/git/.task-worktrees/system
        124/                                                 the task's workspace
            backend/          git worktree, branch task/124
            shared-lib  -> /home/user/git/system/shared-lib  (read only)
            AGENTS.md      -> …

The task's repos (``task.repos``; all repos when none are named) are
worktrees, everything else is a link to the live checkout. A project whose
root is a repo itself gets the root as a worktree too, the
sub-repos inside it. Ignored ``.env`` files are copied in so tests run.

After each implement stage the worker commits what changed (``commit``).
"Übernehmen" (``apply``) rebases the branch onto the live branch (skipped
when the live branch is already merged in; a clean merge if the rebase
conflicts) inside the
worktree and fast-forwards the live checkout — the live tree never sees a
conflict, and uncommitted work of others there stays as it is (git refuses
the fast-forward if it would overwrite it). ``cleanup`` removes the worktree
(and the branch once merged, or when the task was closed/deleted).

Without both env vars the feature is off and stages run in the live checkout
as before.

``WORKER_APPLY_MODE=pr`` (work laptop, GitHub Enterprise): "Übernehmen"
pushes the branch and opens / updates a draft pull request per repo
(``publish_pr``) instead of merging locally; the sweep cleans up once every
PR is merged or closed. ``AT_TASK_BRANCH_PREFIX`` changes the ``task/``
prefix (e.g. ``agent/``).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from ..tasks import hosts

log = logging.getLogger("agent-team")

MAX_DIFF_CHARS = 400_000
MAX_HOSTS = 200          # new addresses looked up per repo; more is a data dump
# Never committed from a worktree, whatever .gitignore says.
_SECRET_RE = re.compile(r"(^|/)(\.env(\.[^/]*)?|[^/]*\.env|[^/]*\.(pem|key)|id_rsa[^/]*|[^/]*\.secret)$")


# The one exception: a template the repo already tracks, see ``_template_ok``.
_TEMPLATE_NAME = ".env.example"
_TEMPLATE_LINE_RE = re.compile(r"\s*(#.*|[A-Za-z_][A-Za-z0-9_]*=)?\s*$")   # blank, comment, KEY= without a value
_REAL_VALUE_MIN = 8   # shorter values of a real .env ("1", "true", a port) say nothing


class GitError(RuntimeError):
    pass


class GitTimeout(GitError):
    """git was cut off: what it had done by then is unknown."""


class Conflict(GitError):
    """The task branch and the live branch do not combine by themselves. The
    live checkout has not moved."""


@dataclass(frozen=True)
class Layout:
    main_root: Path       # live checkout (host path)
    wt_root: Path         # this project's worktrees (host path)
    control: Optional[Path] = None   # state + diff files for the web app

    def ws(self, task_id: int) -> Path:
        return self.wt_root / str(int(task_id))

    def state_path(self, task_id: int) -> Optional[Path]:
        return self.control / "worktrees" / f"{int(task_id)}.json" if self.control else None


def layout(control: Optional[Path] = None) -> Optional[Layout]:
    main = (os.environ.get("WORKER_HOST_ROOT") or "").strip()
    wt = (os.environ.get("WORKER_WORKTREE_ROOT") or "").strip()
    if not main or not wt or not Path(main).is_dir():
        return None
    return Layout(Path(main), Path(wt), control)


APPLY_ROUNDS = 3   # "Übernehmen": checks repeated at most this often when the live branch moves meanwhile
APPLY_MODE = (os.environ.get("WORKER_APPLY_MODE") or "merge").strip().lower()
BRANCH_PREFIX = os.environ.get("AT_TASK_BRANCH_PREFIX") or "task/"


def branch(task_id: int) -> str:
    return f"{BRANCH_PREFIX}{int(task_id)}"


def _git(cwd: Path, *args: str, env: Optional[dict] = None, check: bool = True) -> str:
    # errors="replace": a patch may carry bytes that are not UTF-8 (a PDF git
    # takes for text) — that must not fail the call.
    try:
        r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           env={**os.environ, "GIT_EDITOR": "true", **(env or {})}, timeout=300)
    except subprocess.TimeoutExpired as e:
        raise GitTimeout(f"git {' '.join(args)} ({cwd}): nach {e.timeout:.0f} s abgebrochen") from None
    if check and r.returncode != 0:
        raise GitError(f"git {' '.join(args)} ({cwd}): {(r.stderr or r.stdout).strip()[:1500]}")
    return r.stdout


def _ok(cwd: Path, *args: str) -> bool:
    try:
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, timeout=120).returncode == 0
    except subprocess.TimeoutExpired as e:
        raise GitTimeout(f"git {' '.join(args)} ({cwd}): nach {e.timeout:.0f} s abgebrochen") from None


def _is_repo(p: Path) -> bool:
    return (p / ".git").exists()


def _is_worktree(p: Path) -> bool:
    return (p / ".git").is_file() and not p.is_symlink()


def sub_repos(main_root: Path) -> list[str]:
    return sorted(d.name for d in main_root.iterdir()
                  if d.is_dir() and not d.is_symlink() and not d.name.startswith(".") and _is_repo(d))


def _main_repo(lay: Layout, name: str) -> Path:
    return lay.main_root / name if name else lay.main_root


def live_branch(repo: Path) -> str:
    if not repo.is_dir():      # e.g. a second worktree a stage added under another name
        raise GitError(f"{repo.name}: im Live-Ordner gibt es kein Repo dieses Namens")
    b = _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).strip()
    if not b:
        raise GitError(f"{repo}: live checkout is not on a branch (detached HEAD)")
    return b


def _copy_env_files(repo: Path, dst: Path, live: Optional[Path] = None) -> None:
    """The ignored .env files of a checkout. ``live`` (``repo`` is a task's folder): one the
    task has changed since it got its copy is its own doing, the live one goes instead."""
    got = (repo / ".git").stat().st_mtime if live else 0.0     # a copy keeps the older time of its source
    out = _git(repo, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", check=False)
    for rel in out.splitlines():
        if rel.endswith("/"):
            continue
        name = rel.rsplit("/", 1)[-1]
        src = repo / rel
        if live and src.is_file() and (src.is_symlink() or src.stat().st_mtime > got):
            src = live / rel
        if (name == ".env" or name.endswith(".env")) and src.is_file() and not (dst / rel).exists():
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst / rel)


def forget_gone(lay: Layout, repo: Path) -> None:
    """Drop the repo's registrations of our own worktrees (below ``wt_root``)
    whose folder is gone. Not ``git worktree prune``: this process sees only
    the folders mounted into its container, so git would take every worktree
    someone else has elsewhere for deleted and drop its registration."""
    common = _git(repo, "rev-parse", "--git-common-dir", check=False).strip()
    if not common:
        return
    root = lay.wt_root.resolve()
    for reg in sorted((repo / common / "worktrees").glob("*")):
        try:
            if reg.is_symlink() or (reg / "locked").exists():
                continue
            dotgit = Path((reg / "gitdir").read_text(encoding="utf-8").strip())
            # absolute, or relative to the registration (worktree.useRelativePaths)
            folder = (reg.resolve() / dotgit).parent.resolve()
            if root not in folder.parents or (folder / ".git").exists():
                continue
            shutil.rmtree(reg)
            log.info("worktree %s is gone, registration removed", folder)
        except (OSError, UnicodeDecodeError) as e:     # unreadable = not known to be ours
            log.warning("worktree registration %s left alone: %s", reg, e)


def _add_worktree(lay: Layout, repo: Path, path: Path, task_id: int) -> None:
    b = branch(task_id)
    forget_gone(lay, repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    if _ok(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{b}"):
        _git(repo, "worktree", "add", "--quiet", str(path), b)
    else:
        _git(repo, "worktree", "add", "--quiet", "-b", b, str(path), live_branch(repo))
    _copy_env_files(repo, path)


def ensure(lay: Layout, task_id: int, repos: list[str], only: Optional[frozenset[str]] = None) -> Path:
    """Create / complete the task's workspace. Idempotent: repos added to the
    task later become worktrees on the next call (their link is replaced).

    ``only`` (team.yaml ``isolate_repos``): the project's repos are just these
    sub-repos of a shared root (e.g. ``~/git`` with every repo of the user) —
    the others are neither worktrees nor linked into the workspace."""
    ws = lay.ws(task_id)
    subs = [r for r in sub_repos(lay.main_root) if only is None or r in only]
    wanted = [r for r in repos or [] if r in subs] or subs
    if _is_repo(lay.main_root):
        if not _is_worktree(ws):
            if ws.exists() and not any(ws.iterdir()):
                ws.rmdir()
            _add_worktree(lay, lay.main_root, ws, task_id)
    elif only is not None:
        ws.mkdir(parents=True, exist_ok=True)
    else:
        ws.mkdir(parents=True, exist_ok=True)
        for f in lay.main_root.iterdir():
            if f.is_file() and not f.name.startswith(".") and not (ws / f.name).exists():
                (ws / f.name).symlink_to(f)
    for r in subs:
        target = ws / r
        if r in wanted:
            if target.is_symlink():
                target.unlink()
            if not _is_worktree(target):
                _add_worktree(lay, lay.main_root / r, target, task_id)
        elif not target.exists() and not target.is_symlink():
            target.symlink_to(lay.main_root / r)
    return ws


def _claude_projects() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def _claude_key(path: Path) -> str:
    """Claude Code's folder name for a working directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def share_memory(path: Path, main: Path) -> bool:
    """Let an agent working in ``path`` (a task workspace) read and write the
    project's memory — Claude Code keys it by the working directory, so a
    stage in ``.task-worktrees/<project>/<id>`` started with an empty one and
    never saw what the project had learned. Links ``<path>/memory`` to the
    memory of ``main`` (the live checkout the chat and scouts run in). An
    existing non-empty memory folder there is left alone. True when linked."""
    root = _claude_projects()
    src = root / _claude_key(main) / "memory"
    dst = root / _claude_key(path) / "memory"
    if path == main or not src.is_dir():
        return False
    try:
        if dst.is_symlink():
            if os.readlink(dst) == str(src):
                return True
            dst.unlink()
        elif dst.is_dir():
            if any(dst.iterdir()):
                log.warning("task memory %s not empty — not linked to the project memory", dst)
                return False
            dst.rmdir()
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(src)
        return True
    except OSError as e:
        log.warning("task memory not linked (%s): %s", dst, e)
        return False


def worktrees(lay: Layout, task_id: int) -> list[tuple[str, Path]]:
    """(repo name, path) of the task's worktrees; '' = the project root."""
    ws = lay.ws(task_id)
    out = [("", ws)] if _is_worktree(ws) else []
    if ws.is_dir():
        out += [(d.name, d) for d in sorted(ws.iterdir()) if d.is_dir() and _is_worktree(d)]
    return out


def _live_link(lay: Layout, f: Path) -> bool:
    return f.is_symlink() and str(os.readlink(f)).startswith(str(lay.main_root))


def _real_env_values(p: Path) -> set[str]:
    """Values of the real env files lying in this worktree (the copies
    ``_copy_env_files`` made, or what a stage created): what must never show
    up in a template."""
    vals = set()
    for rel in _git(p, "ls-files", "--others", "--cached", "-z", "--", "*.env", check=False).split("\0"):
        f = p / rel
        if not rel or f.is_symlink() or not f.is_file():
            continue
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for ln in lines:
            _, sep, v = ln.partition("=")
            v = v.strip().strip("'\"")
            if sep and not ln.lstrip().startswith("#") and len(v) >= _REAL_VALUE_MIN:
                vals.add(v)
    return vals


def _template_ok(p: Path, path: str) -> bool:
    """A secret-looking name the worker commits all the same: ``.env.example``
    that HEAD already tracks, when every added line is blank, a comment or a
    ``KEY=`` without a value, and none repeats a value of a real env file of
    this worktree. Anything else stays out and is reported (``left_out``)."""
    f = p / path
    if path.rsplit("/", 1)[-1] != _TEMPLATE_NAME or f.is_symlink() or not f.is_file():
        return False
    if not _ok(p, "cat-file", "-e", f"HEAD:{path}"):
        return False
    try:
        added = [ln[1:] for ln in _git(p, "diff", "HEAD", "-U0", "--no-color", "--no-ext-diff", "--", path).splitlines()
                 if ln.startswith("+") and not ln.startswith("+++")]
    except GitError:
        return False
    if not all(_TEMPLATE_LINE_RE.match(ln) for ln in added):
        return False
    real = _real_env_values(p)
    return not any(v in ln for ln in added for v in real)


def _kept_out(lay: Layout, p: Path, path: str) -> bool:
    """``commit`` never takes this path: a link to the live checkout, or a
    name that looks like a secret (but see ``_template_ok``)."""
    return _live_link(lay, p / path) or (bool(_SECRET_RE.search(path)) and not _template_ok(p, path))


def left_out(lay: Layout, task_id: int) -> list[str]:
    """Changed or new files in the task's worktrees that ``commit`` leaves out
    because their name looks like a secret, as ``<repo>/<path>``. No stage can
    commit them either, so the stages and the user are told (worker,
    ``prompt_section``). Ignored files (the copied ``.env``) are nobody's
    change and not listed."""
    out = []
    for name, p in worktrees(lay, task_id):
        try:
            entries = _git(p, "status", "--porcelain", "-z", "--untracked-files=all").split("\0")
        except GitError:
            continue
        skip = False
        for e in entries:
            if skip or len(e) < 4:      # the second path of a rename
                skip = False
                continue
            skip = e[0] in "RC"
            path = e[3:]
            f = p / path
            if path.endswith("/") or _live_link(lay, f) or not _SECRET_RE.search(path) or _template_ok(p, path):
                continue
            out.append(f"{name}/{path}" if name else path)
    return sorted(out)


def has_markers(f: Path) -> bool:
    """Conflict markers of an unresolved merge in the file."""
    try:
        lines = f.read_bytes().splitlines()
    except OSError:
        return False
    return any(ln.startswith(b"<<<<<<< ") for ln in lines) and any(ln.startswith(b">>>>>>> ") for ln in lines)


def _drop_unfinished_merge(p: Path) -> None:
    """A merge somebody began and left with conflict markers (agent stopped,
    worker restarted) is taken back: ``add -A`` would commit the markers, and
    the live branch would then count as merged in."""
    open_ = {s for s in _git(p, "diff", "--name-only", "--diff-filter=U", "-z").split("\0") if s}
    if any(has_markers(p / s) for s in open_):
        log.warning("%s: unfinished merge taken back (%s)", p, ", ".join(sorted(open_)))
        _git(p, "merge", "--abort")


def commit(lay: Layout, task_id: int, message: str, env: Optional[dict] = None) -> list[str]:
    """Commit everything a stage left in the task's worktrees (without
    secrets and the links to the live checkout). Returns the repos committed;
    what the secret filter left out is logged and listed by ``left_out``."""
    done = []
    for name, p in worktrees(lay, task_id):
        _drop_unfinished_merge(p)
        _git(p, "add", "-A", env=env)
        staged = [s for s in _git(p, "diff", "--cached", "--name-only", "-z").split("\0") if s]
        drop = [s for s in staged if _kept_out(lay, p, s)]
        if drop:
            _git(p, "reset", "-q", "--", *drop)
            secret = [f"{name}/{s}" if name else s for s in drop if not _live_link(lay, p / s)]
            if secret:
                log.warning("task %s: not committed (name looks like a secret): %s", task_id, ", ".join(secret))
        if _ok(p, "diff", "--cached", "--quiet"):
            continue
        _git(p, "commit", "-q", "-m", message, env=env)
        done.append(name or ".")
    return done


def state(lay: Layout, task_id: int) -> dict:
    """What the branch holds compared to the live branch, per repo."""
    b = branch(task_id)
    repos = {}
    trees = worktrees(lay, task_id)
    subs = {f"{n}/" for n, _ in trees if n}
    for name, p in trees:
        main = _main_repo(lay, name)
        try:
            base = live_branch(main)
        except GitError as e:
            repos[name or "."] = {"error": str(e)}
            continue
        ahead = int(_git(main, "rev-list", "--count", f"{base}..{b}").strip() or 0)
        behind = int(_git(main, "rev-list", "--count", f"{b}..{base}").strip() or 0)
        stat = _git(main, "diff", "--shortstat", f"{base}...{b}").strip()
        status = _git(p, "status", "--porcelain")
        # dirty: anything at all, in a root repo also the links to the other
        # repos (the test gate goes by it); unsaved: work of the task.
        unsaved = bool(_unsaved(lay, p, status.splitlines(), subs if name == "" else set()))
        repos[name or "."] = {"base": base, "ahead": ahead, "behind": behind, "stat": stat,
                              "dirty": bool(status.strip()), "unsaved": unsaved}
    return {"branch": b, "workspace": str(lay.ws(task_id)), "repos": repos,
            "pending": any(r.get("ahead") for r in repos.values())}


def catch_up(lay: Layout, task_id: int, names: Optional[set[str]] = None) -> list[str]:
    """Fast-forward worktrees that hold no work of the task yet (nothing
    committed, nothing changed) to the current live branch, so checks run on
    today's code instead of the state of the day the task was created.
    Returns the repos moved; a repo with own work is never touched."""
    moved = []
    for name, p in worktrees(lay, task_id):
        key = name or "."
        if names is not None and key not in names:
            continue
        try:
            base = live_branch(_main_repo(lay, name))
            if _ok(p, "merge-base", "--is-ancestor", base, "HEAD"):
                continue
            if _git(p, "status", "--porcelain").strip():
                continue
            if int(_git(p, "rev-list", "--count", f"{base}..HEAD").strip() or 0):
                continue   # own commits: the gates and "Übernehmen" rebase those
            _git(p, "merge", "--ff-only", "--quiet", base)
            moved.append(key)
        except GitError:
            continue
    return moved


def diff(lay: Layout, task_id: int) -> str:
    b = branch(task_id)
    parts = []
    for name, p in worktrees(lay, task_id):
        main = _main_repo(lay, name)
        try:
            base = live_branch(main)
        except GitError:
            continue
        d = _git(main, "diff", "--stat", "--patch", f"{base}...{b}", check=False)
        if d.strip():
            parts.append(f"##### {name or '.'} ({base}...{b})\n{d}")
    out = "\n".join(parts)
    return out if len(out) <= MAX_DIFF_CHARS else out[:MAX_DIFF_CHARS] + "\n…(gekürzt)…\n"


def new_hosts(lay: Layout, task_id: int) -> dict[str, Optional[list[list[str]]]]:
    """Per repo the internet addresses that the branch adds to its code and
    that were not in it before: [host, file] (tasks/hosts.py). None = could
    not look; the release then waits for the user."""
    b, out = branch(task_id), {}
    for name, p in worktrees(lay, task_id):
        main = _main_repo(lay, name)
        try:
            start = _git(main, "merge-base", live_branch(main), b).strip()
            found: dict[str, str] = {}
            path = ""
            for line in _git(main, "diff", "--unified=0", "--no-color", "--no-ext-diff", f"{start}..{b}").splitlines():
                if line.startswith(("+++ b/", '+++ "b/', "+++ /dev/null")):
                    path = line.split("b/", 1)[1].rstrip('\t"') if "b/" in line else ""
                elif line.startswith("+") and path and hosts.code(path):
                    for host in hosts.named(line[1:]):
                        found.setdefault(host, path)
            found = dict(sorted(found.items())[:MAX_HOSTS])
            if found:
                rx = "|".join(re.escape(h).replace(r"\.", r"\\?\.").replace(r"\-", "-") for h in found)
                old = set()
                for hit in _git(main, "grep", "-IiE", "--null", "-e", rx, start, "--", ".", check=False).splitlines():
                    where, _, text = hit.partition("\0")
                    if hosts.code(where) and not hosts.DATA.search(where):     # named only in docs or data: not in use
                        old |= hosts.named(text)
                found = {h: f for h, f in found.items() if h not in old}
            out[name or "."] = [[h, f] for h, f in found.items()]
        except GitError as e:
            log.warning("[task %s] %s: new addresses not looked for: %s", task_id, name or ".", e)
            out[name or "."] = None
    return out


# The state file has several writers in this process (a stage, "Übernehmen",
# the sweep) and a reader in the web app: one read-change-write at a time, and
# never a half-written file.
_STATE_LOCK = threading.RLock()
# Written by the gates and "Übernehmen"; they survive ``write_state``.
KEPT_KEYS = ("deploy_all", "applied", "applied_at", "deploy_repos", "deploy_files", "deploy_images", "suites", "suites_baseline",
             "suites_evidence", "apply_failed", "services", "merge_unseen")


def read_state(lay: Layout, task_id: int) -> dict:
    p = lay.state_path(task_id)
    try:
        st = json.loads(p.read_text(encoding="utf-8")) if p else {}
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)       # mkstemp: 0600, but the web app reads it
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def update_state(lay: Layout, task_id: int, change: Callable[[dict], None]) -> dict:
    """Read, let ``change`` edit it, write back, as one step."""
    p = lay.state_path(task_id)
    if p is None:
        return {}
    with _STATE_LOCK:
        st = read_state(lay, task_id)
        change(st)
        _write_atomic(p, json.dumps(st, ensure_ascii=False))
        return st


def write_state(lay: Layout, task_id: int, extra: Optional[dict] = None) -> dict:
    st = state(lay, task_id)
    if extra:
        st.update(extra)
    path = lay.state_path(task_id)
    if path is not None:
        text = diff(lay, task_id)
        for name, new in new_hosts(lay, task_id).items():
            st["repos"].get(name, {})["new_hosts"] = new

        def change(old: dict) -> None:
            for k in KEPT_KEYS:
                if k in old and k not in st:
                    st[k] = old[k]
            old.clear()
            old.update(st)
        with _STATE_LOCK:
            update_state(lay, task_id, change)
            _write_atomic(path.with_suffix(".diff"), text)
    return st


# Session notes the agents rewrite all the time in the live checkout. A task
# that touches them (e.g. untracks them) must not be refused
# because the live copy is "locally modified": set them aside, merge, and put
# the live content back (it is newer than anything on the branch).
NOTE_PATHS = (".claude/SESSION.md", ".claude/session.log")


def _set_notes_aside(main: Path) -> dict[str, bytes]:
    saved: dict[str, bytes] = {}
    for rel in NOTE_PATHS:
        f = main / rel
        dirty = _git(main, "status", "--porcelain", "--", rel, check=False).strip()
        if f.is_file() and dirty and not dirty.startswith("??"):
            saved[rel] = f.read_bytes()
            _git(main, "checkout", "--", rel, check=False)
    return saved


def _put_notes_back(main: Path, saved: dict[str, bytes]) -> None:
    for rel, data in saved.items():
        (main / rel).parent.mkdir(parents=True, exist_ok=True)
        (main / rel).write_bytes(data)


def _onto(p: Path, base: str, env: Optional[dict] = None) -> None:
    """Make the branch checked out in ``p`` contain ``base``, so the live
    checkout can fast-forward. Nothing to do when ``base`` is already an
    ancestor (e.g. a stage merged the live branch to resolve a conflict:
    rebasing would replay the old commits and hit the same conflict again).
    Otherwise rebase; if that conflicts, try a plain merge, which succeeds
    whenever the final trees combine cleanly. Raises GitError if both fail."""
    if _ok(p, "merge-base", "--is-ancestor", base, "HEAD"):
        return
    try:
        _git(p, "rebase", "--quiet", base, env=env)
        return
    except GitError as e:
        _git(p, "rebase", "--abort", check=False)
        err = e
    try:
        _git(p, "merge", "--quiet", "--no-edit", base, env=env)
    except GitError:
        _git(p, "merge", "--abort", check=False)
        raise err from None


def reset_to(p: Path, commit_: str) -> None:
    """Take back what was done in the worktree since ``commit_``."""
    log.warning("%s: back to %s, conflict markers were left", p, commit_[:10])
    _git(p, "reset", "--hard", "--quiet", commit_)


def conflicted_files(p: Path, base: str) -> list[str]:
    """Files that conflict between ``base`` and the branch checked out in
    ``p`` (``git merge-tree``, nothing is written to the worktree)."""
    try:
        r = subprocess.run(["git", "-C", str(p), "merge-tree", "--write-tree", "--name-only", "--no-messages",
                            base, "HEAD"], capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return []
    if r.returncode == 0:
        return []
    return [ln.strip() for ln in r.stdout.splitlines()[1:] if ln.strip()]


def sync_live(lay: Layout, task_id: int, env: Optional[dict] = None) -> list[dict]:
    """Bring the task's branch up to date with each repo's live branch (rebase,
    else merge — ``_onto``) so later stages and the release see the state that
    would be applied. Returns the repos where neither works, for an agent to
    resolve: ``[{repo, path, base, files, head}]``. Done before the final review and
    before the release: a conflict found only at the release used to stop a
    reviewed task (#89 2026-12-03)."""
    commit(lay, task_id, f"Task #{task_id}: Zwischenstand vor dem Abgleich mit dem Live-Branch", env)
    out = []
    for name, p in worktrees(lay, task_id):
        main = _main_repo(lay, name)
        base = live_branch(main)
        if _ok(p, "merge-base", "--is-ancestor", base, "HEAD"):
            continue
        try:
            _onto(p, base, env)
        except GitError:
            out.append({"repo": name or ".", "path": str(p), "base": base, "files": conflicted_files(p, base),
                        "head": _git(p, "rev-parse", "HEAD").strip()})
    return out


def apply(lay: Layout, task_id: int, env: Optional[dict] = None,
          check: Optional[Callable[[list[tuple[str, Path]]], None]] = None) -> list[str]:
    """Bring the task's branch into the live checkout: rebase onto the live
    branch in the worktree, then fast-forward the live checkout. Raises
    GitError with a readable reason (conflict, would overwrite local changes)
    before touching the live checkout of any repo if a rebase fails.

    ``check([(repo, worktree), …])`` runs after the rebases, before the live
    checkout moves (the test gate); it raises GitError to refuse."""
    b = branch(task_id)
    commit(lay, task_id, f"Task #{task_id}: letzte Änderungen vor dem Übernehmen", env)
    todo = []
    for name, p in worktrees(lay, task_id):
        main = _main_repo(lay, name)
        base = live_branch(main)
        if int(_git(main, "rev-list", "--count", f"{base}..{b}").strip() or 0) == 0:
            continue
        try:
            _onto(p, base, env)
        except GitError as e:
            raise Conflict(f"{name or '.'}: Konflikt mit dem aktuellen {base} — {e}") from None
        todo.append((name, main, base, p))
    if check and todo:
        # The check can take minutes (test suites). If a live branch moved
        # meanwhile (another task's release, a commit in the live checkout),
        # the fast-forward below would be refused: bring the branch onto it
        # again and repeat the check (it skips commits it found green).
        for _ in range(APPLY_ROUNDS):
            check([(name or ".", p) for name, _, _, p in todo])
            moved = [(name, base, p) for name, _, base, p in todo
                     if not _ok(p, "merge-base", "--is-ancestor", base, "HEAD")]
            if not moved:
                break
            for name, base, p in moved:
                try:
                    _onto(p, base, env)
                except GitError as e:
                    raise Conflict(f"{name or '.'}: Konflikt mit dem aktuellen {base} — {e}") from None
        else:
            raise GitError("Der Live-Branch hat sich während der Prüfung mehrfach geändert — nichts übernommen, "
                           "bitte noch einmal versuchen.")
    out = []
    for name, main, base, _ in todo:
        done = f" — bereits übernommen: {', '.join(out)}" if out else ""
        try:
            notes = _set_notes_aside(main)
            try:
                _git(main, "merge", "--ff-only", "--quiet", b, env=env)
            finally:
                _put_notes_back(main, notes)
            head = _git(main, "rev-parse", "--short", "HEAD", check=False).strip()
        except GitTimeout as e:
            raise GitTimeout(f"{name or '.'}: Übernehmen nach {base} abgebrochen, Stand dieses Repos unklar — "
                             f"{e}{done}") from None
        except GitError as e:
            raise GitError(f"{name or '.'}: Übernehmen nach {base} abgelehnt (lokale Änderungen im Live-Ordner?) — "
                           f"{e}{done}") from None
        except OSError as e:
            raise GitTimeout(f"{name or '.'}: Fehler beim Übernehmen nach {base}, Stand dieses Repos unklar — "
                             f"{e}{done}") from e
        out.append(f"{name or '.'} → {base} {head}")
    return out


def _gh(cwd: Path, *args: str, env: Optional[dict] = None, check: bool = True) -> str:
    r = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True,
                       env={**os.environ, **(env or {})})
    if check and r.returncode != 0:
        raise GitError((r.stderr or r.stdout).strip()[-1500:] or f"gh {args[0]} failed")
    return r.stdout


def publish_pr(lay: Layout, task_id: int, title: str, body: str, env: Optional[dict] = None,
               check: Optional[Callable[[list[tuple[str, Path]]], None]] = None) -> list[str]:
    """Push the task branch of every repo with commits and open a draft PR
    (or update the existing one). Rebases onto the remote base first, so the
    PR shows only the task's changes. Returns "repo → url" lines."""
    b = branch(task_id)
    commit(lay, task_id, f"Task #{task_id}: letzte Änderungen vor dem PR", env)
    out = []
    for name, p in worktrees(lay, task_id):
        main = _main_repo(lay, name)
        base = live_branch(main)
        _git(p, "fetch", "--quiet", "origin", base, env=env)
        if int(_git(p, "rev-list", "--count", f"origin/{base}..{b}").strip() or 0) == 0:
            continue
        try:
            _onto(p, f"origin/{base}", env)
        except GitError as e:
            raise GitError(f"{name or '.'}: Konflikt mit origin/{base} — {e}") from None
        if check:
            check([(name or ".", p)])
        _git(p, "push", "--quiet", "--force-with-lease", "-u", "origin", f"{b}:{b}", env=env)
        url = _gh(p, "pr", "view", b, "--json", "url", "--jq", ".url", env=env, check=False).strip()
        if not url:
            url = _gh(p, "pr", "create", "--draft", "--base", base, "--head", b,
                      "--title", title[:250], "--body", body[:60000], env=env).strip().splitlines()[-1]
        out.append(f"{name or '.'} → {url}")
    return out


def pr_states(lay: Layout, task_id: int) -> dict[str, str]:
    """repo -> PR state (OPEN / MERGED / CLOSED) for repos whose branch has one."""
    b = branch(task_id)
    out = {}
    for name, p in worktrees(lay, task_id):
        st = _gh(p, "pr", "view", b, "--json", "state", "--jq", ".state", check=False).strip()
        if st:
            out[name or "."] = st
    return out


def _unsaved(lay: Layout, p: Path, status: list[str], skip: set[str]) -> list[str]:
    """``git status --porcelain`` lines that are work of the task: not the
    nested sub-repo worktrees, and nothing ``commit`` would leave out anyway
    (secrets, links to the live checkout)."""
    out = []
    for ln in status:
        path = ln[3:].strip().strip('"')
        if not ln.strip() or path in skip:
            continue
        f = p / path.rstrip("/")
        if ln.startswith("??") and (_SECRET_RE.search(path) or (f.is_symlink()
                                    and str(os.readlink(f)).startswith(str(lay.main_root)))):
            continue
        out.append(ln)
    return out


def _owner_repo(p: Path) -> Path:
    """The repo a worktree belongs to, asked from the worktree itself: a stage
    may have added a second worktree of a repo under a name of its own."""
    return (p / _git(p, "rev-parse", "--git-common-dir").strip()).resolve().parent


def _loose_commits(p: Path) -> bool:
    """HEAD is detached on commits no branch or tag holds: they would be lost."""
    return (not _ok(p, "symbolic-ref", "--quiet", "HEAD")
            and not _git(p, "for-each-ref", "--contains", "HEAD", "--count=1").strip())


def cleanup(lay: Layout, task_id: int, drop_branch: bool = False, force: bool = True) -> bool:
    """Remove the workspace. The branch goes too when it is merged, or when
    ``drop_branch`` (task closed / deleted).

    ``force=False`` (a done task): a worktree with uncommitted changes or
    untracked files (``git status --porcelain``; ignored files such as caches
    do not count) is kept, with its folder and branch; returns False then.
    A closed or deleted task was discarded on purpose and goes regardless.

    A second worktree of a repo under another name (no such repo in the live
    folder) goes too, but its branch stays: nobody checked whether that one
    was taken over. A done task keeps it when it has commits on no branch."""
    b = branch(task_id)
    trees = worktrees(lay, task_id)
    if not force:
        subs = {f"{n}/" for n, _ in trees if n}   # sub-repo worktrees inside the root one
        for name, p in trees:
            try:
                dirty = "\n".join(_unsaved(lay, p, _git(p, "status", "--porcelain").splitlines(),
                                            subs if name == "" else set()))
                if not dirty and not _is_repo(_main_repo(lay, name)) and _loose_commits(p):
                    dirty = "commits on no branch"
            except GitError as e:
                dirty = str(e)
            if dirty:
                log.warning("task %s: worktree %s kept, not clean: %s", task_id, p, dirty[:300])
                return False
    for name, p in sorted(trees, key=lambda t: t[0] == ""):   # sub-repos before the root
        main = _main_repo(lay, name)
        if not _is_repo(main):
            try:
                _git(_owner_repo(p), "worktree", "remove", "--force", str(p), check=False)
            except (GitError, OSError) as e:       # the folder goes below, the registration stays
                log.warning("task %s: worktree %s not unregistered: %s", task_id, p, e)
            continue
        _git(main, "worktree", "remove", "--force", str(p), check=False)
        _git(main, "branch", "-D" if drop_branch else "-d", b, check=False)
    shutil.rmtree(lay.ws(task_id), ignore_errors=True)
    if lay.ws(task_id).exists():
        log.warning("task %s: workspace folder kept files it could not delete (%s)", task_id, lay.ws(task_id))
    for left in lay.wt_root.glob(f".vorher-{task_id}-*"):     # test_gate._checkout in a worker that died
        shutil.rmtree(left, ignore_errors=True)
    for name in [""] + sub_repos(lay.main_root):
        if _is_repo(_main_repo(lay, name)):
            forget_gone(lay, _main_repo(lay, name))
    return True


def task_ids(lay: Layout) -> list[int]:
    """Tasks that still have a worktree. A folder whose worktrees are gone
    but which kept files a container wrote as root (caches, logs) is not a
    workspace any more: the sweep would otherwise "remove" it every round
    and, with it, try to remove containers named after that task number."""
    if not lay.wt_root.is_dir():
        return []
    return sorted(int(d.name) for d in lay.wt_root.iterdir()
                  if d.name.isdigit() and worktrees(lay, int(d.name)))


def stage_env(lay: Layout, task_id: int, base: dict) -> dict:
    """Stage environment: env vars pointing at the live checkout (e.g.
    HOST_<PROJECT>_ROOT, used for ``docker run -v``) point at the workspace."""
    ws = str(lay.ws(task_id))
    main = str(lay.main_root).rstrip("/")
    env = dict(base)
    for k, v in os.environ.items():
        if k != "WORKER_HOST_ROOT" and v.rstrip("/") == main:
            env[k] = ws
    env["AT_TASK_WORKSPACE"] = ws
    return env


def prompt_section(lay: Layout, task_id: int) -> str:
    ws = lay.ws(task_id)
    b = branch(task_id)
    trees = [n or "(Projekt-Wurzel)" for n, _ in worktrees(lay, task_id)]
    out = left_out(lay, task_id)
    left = ("\n  **Changed here but left out of the commits for that reason: "
            + ", ".join(f"`{x}`" for x in out[:20]) + ".** No stage can commit these, and a re-run does\n"
            "  not change that: it is not a reason to fail a stage or a review. Name the\n"
            "  file in your result as something the user must commit by hand (or keep\n"
            "  its change to comments and empty `KEY=` lines if it is a tracked\n"
            "  `.env.example`).") if out else ""
    return f"""### Your workspace — isolated (binding, overrides paths in your role text)
You work in `{ws}` on branch `{b}`: a git worktree per repo of this task
({", ".join(trees) or "none"}), not the live checkout `{lay.main_root}`.
Other folders in it are links to the live checkout: read them, never write
into them. To change another repo, first make it a worktree:
`rm {ws}/<repo> && git -C {lay.main_root}/<repo> worktree add {ws}/<repo> {b} 2>/dev/null || git -C {lay.main_root}/<repo> worktree add -b {b} {ws}/<repo>`.
- Paths in your role text under `{lay.main_root}` or `/workspaces/...` mean
  this workspace (`$AT_TASK_WORKSPACE`); test containers mount from here,
  e.g. `docker run --rm -v {ws}/<repo>:/app …`.
- You need not commit: the worker commits what you changed on `{b}` after
  your stage — except files whose name looks like a secret (`.env*`, `*.env`,
  `*.pem`, `*.key`, `*.secret`, `id_rsa*`): those it never commits. The one
  exception is an `.env.example` the repo already tracks, as long as you add
  only comments and `KEY=` lines without a value.{left}
- Never push, never merge into the live branch, never open a
  pull request — the user's "Übernehmen" does that. If your goal is
  to resolve a conflict with the live branch: `git -C {ws}/<repo> merge <live
  branch>` in the worktree, resolve, commit the merge (keep both sides'
  additions unless they truly contradict); "Übernehmen" keeps that merge.
- Never start, build or recreate live services from here (`docker compose
  up/build` of a real service): the live system runs from the live checkout.
  Deploying is the release stage's job after the user approved merging."""
