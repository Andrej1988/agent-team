"""Test suites the worker runs itself — code decides, not the agent.

team.yaml::

    test_suites:
      backend:                      # repo (sub-repo folder; "." = the project root repo)
        run: >-
          docker run --rm --name {name} --memory 4g -v {repo}:/app:ro -w /app
          backend:latest python -m pytest -q -p no:cacheprovider
        timeout_min: 15             # default 20
        timeout_full_min: 90        # optional: the command has a full mode (see below)
        admit_min: 20               # optional: longest wait for shared memory (see "Clock")
        selects_tests: true         # the command passes $AT_PYTEST_ARGS to pytest
        counts: true                # optional: green needs a passed test in the output (see "Green")
        slow_on_change:             # optional: slow tests a task runs when it touches their subject
          - paths: ["src/engine/**"]
            tests: [tests/test_engine_slow.py]
    test_suites_live:               # daily run on the live checkout
      hour: 3                       # local time, default 3
      channel: myproject-tests      # where a red suite is reported

Memory: a suite's run reports its container's peak (a line
``AT_MEMORY_PEAK <key> <bytes>``, key = container name without the
``task-<scope>-suite-`` prefix); the worker keeps the last peaks per key and
passes ``AT_SUITE_MEMORY="<key>=<size> …"`` (1.5 × the highest recent peak,
at least 1 GiB) to the next run, which uses it instead of its configured
limit. Containers in a shared memory budget then reserve what they need, not
a generous guess. A run that ends abnormally is repeated with the configured
limit (``run``).

Clock: ``timeout_min`` measures the run, not the queue in front of it. A
command that may have to wait for a shared memory budget prints the line
``AT_WAITING`` before it starts such a container and ``AT_STARTED`` as the
container's first output (any number of times). In between the clock stands
still; all waits together may take ``admit_min``. Without these lines the
clock runs from the start of the command.

Kinds of a result: ``tests`` (a verdict: green, red tests, code that cannot be
imported), ``timeout``, ``admission`` (never got its memory) and ``infra`` (no
verdict: docker, a crash, no output). Only the first says something about the
code; the others are never green and never "a test failed".

Green: exit code 0 *and* at least one passed test. The second part needs a
runner whose output we can read: it applies when the output looks like
pytest's and always for suites with ``selects_tests`` (those are pytest).
``counts: false`` = the exit code alone decides (another test runner);
``counts: true`` = "N passed" is required whatever the output looks like. Red
tests in pytest's final line are red whatever the exit code says. A
run that selected no file (``$AT_PYTEST_ARGS`` names none of a sub-folder)
says so with a line "keine ausgewählten Tests …" / "no selected tests …".

Slow tests of a task: when the task changed a file that matches one of
``slow_on_change``'s ``paths`` (fnmatch on the repo-relative path, ``**`` = any
depth) or one of its ``tests``, the end gate and "Übernehmen" pass
``AT_SLOW_FILES="<file> …"``; the command runs them after its normal run, within
the same ``timeout_min``.

Full mode: slow tests that the normal run leaves out. A suite with
``timeout_full_min`` gets a second run at night (and only there: tasks,
"Übernehmen", a manual or a late catch-up run stay fast; ``live_run.py``) with
``AT_FULL=1 AT_FULL_ONLY=1``, that time limit and ``AT_FULL_ADMIT_TIMEOUT``
(seconds one container may wait for the shared memory budget). With
``AT_FULL`` alone the command runs its normal suite first. It prints
``… default run rc=<n> …`` (``rc=0 (skipped, AT_FULL_ONLY)`` when it left the
normal run out) and per slow file one line
``AT_FULL_RESULT <key> <file> <marker> rc=<n> dur=<s> … [error=<why>]``; its
exit code is red when either part is. No such line at all counts as red: a
full run that ran nothing must not look green. On a time limit the command
gets TERM and ``STOP_GRACE_FULL_S`` to remove its containers before KILL.

``{repo}`` is the repo's absolute host path (shell-quoted), ``{name}`` a
container name prefix the worker kills on a timeout (``{name}`` and
``{name}-…``), ``{team}`` the team folder
(e.g. ``bash {team}/run-suite.sh {repo} {name} backend:latest``). The whole suite, never a
subset: a test that is not run cannot fail.

Warnings: a line ``AT_WARN <text>`` on stdout says something worth knowing that
is no red test (skipped for a missing service, a test close to its limit). It
goes to ``Result.warnings`` and never changes a verdict; the daily run reports
it when it is new or gone (``live_run.py``), so keep numbers that change every
night out of the text.

Where they run:

- **start of a task** (first implement stage, repos the task names): what is
  red already is told to the agent as "not your job"; only a starting point
  the end gate could not tell apart later (broken imports, a suite without
  ``selects_tests``) makes the stage ask the user.
- **end of the last implement stage** (repos the task changed; release stages
  do not count): red turns the stage's verdict into ``fail`` (backend,
  ``tasks/db.complete_stage``), which sends the task back for a fix; the same
  repo red twice blocks it.
- **"Übernehmen"** (after the rebase onto the live branch, before the live
  checkout moves): exactly the code that lands must be green.

Tests that fail on the live branch too, with the same error, do not hold a task
up (``test_gate.compare_live``); a run without a verdict is repeated once later.
- **daily on the live checkout** (``live_run.py``): catches commits made
  outside tasks.

One suite at a time, through a queue: tasks first, in order, then the daily
run (``_Queue``). Every run leaves one line in ``history.jsonl``.
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import logging
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

log = logging.getLogger("agent-team")

DEFAULT_TIMEOUT_MIN = 20
DEFAULT_ADMIT_MIN = 20
TAIL_LINES = 40
MAX_FAILED = 30        # shown in a report; Result.failed keeps all
KINDS = ("tests", "timeout", "admission", "infra")

# pytest's lines. Ids may contain spaces and brackets inside [...]; a log line
# ("ERROR some.module: …") is not an id.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_ID_RE = re.compile(r"^(?:SUBFAILED(?:\[.*?\]|\(.*?\))*|FAILED|ERROR)\s+"
                    r"([^\s:]+\.py(?:::[^\[\s]*(?:\[.*?\])?)?)(?:\s+-\s(.*))?$")
_INFO_RE = re.compile(r"^=+ short test summary info =+$")
_COUNT = (r"\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?|rerun"
          r"|subtests passed|subtests failed)")
_FINAL_RE = re.compile(rf"^=*\s*((?:{_COUNT}(?:, {_COUNT})*|no tests (?:ran|collected)(?:, {_COUNT})*)"
                       r" in [\d.]+s(?: \(.*\))?)\s*=*$")
_PYTEST_RE = re.compile(r"^=+ test session starts =+$|^=+ short test summary info =+$"
                        r"|^[.FEsxX]+\s+\[\s*\d+%\]$", re.M)
_CONFTEST_RE = re.compile(r"^ImportError while loading conftest '(?:/app/)?([^']+)'", re.M)
# pytest stopped by the code under test (a hook in conftest.py, its ini file).
_SETUP_RE = {3: re.compile(r"^INTERNALERROR> ", re.M), 4: re.compile(r"^ERROR: ", re.M)}
_CRASH_RE = re.compile(r"\bworker '?gw\d+'? crashed while running\b|^\[gw\d+\] node down\b", re.M)
_NONE_RE = re.compile(r"^(keine ausgewählten Tests|no selected tests)\b.*$", re.M | re.I)
# Other runners: the last line with counts, "FAILED <name>", "ERROR <path>".
_SUMMARY_RE = re.compile(r"\b\d+ (passed|failed|errors?|error)\b")
_OTHER_ID_RE = re.compile(r"^(?:FAILED\s+(\S*[^\s:])|ERROR\s+(\S*(?:::|/)\S*[^\s:]))(?:\s|$)")
_N_RE = re.compile(r"(\d+) (passed|failed|error|skipped)")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_PEAK_RE = re.compile(r"^AT_MEMORY_PEAK (\S+) (\d+)\s*$", re.M)
# Line coverage the run reported (``AT_COVERAGE=1``): "AT_COVERAGE <key> <subdir>
# <json>", json = {file relative to the subdir: [executed ranges, missing ranges]}.
_COV_RE = re.compile(r"^AT_COVERAGE (\S+) (\S+) (.*)$", re.M)

# The command waits for the shared memory budget / got it (see "Clock").
WAITING, STARTED = "AT_WAITING", "AT_STARTED"
_CLOCK_RE = re.compile(rf"^(?:{WAITING}|{STARTED})[ \t]*\n?", re.M)

_WARN_RE = re.compile(r"^AT_WARN(?:[ \t]+(.*))?$\n?", re.M)
WARNINGS_KEPT = 50     # per run
WARNING_CHARS = 300

_FULL_RE = re.compile(r"^AT_FULL_RESULT (\S+) (\S+) (\S+) (.*)$", re.M)
_DEFAULT_RC_RE = re.compile(r"^.*\bdefault run rc=(-?\d+).*$", re.M)
_ERROR_RE = re.compile(r"^.*\| ERROR \| .*$", re.M)
FULL_ADMIT_TIMEOUT_S = 900
STOP_GRACE_S = 5
STOP_GRACE_FULL_S = 30
FULL_WINDOW_H = 3      # slow tests start at most this long after the nightly run's hour

# One line per suite run (see ``record_history``). Set by the worker.
HISTORY_FILE: Optional[Path] = None
HISTORY_MAX_BYTES = 2 << 20
HISTORY_FAILED = 50

# Adaptive memory limits (see the module doc). Set by the worker.
MEMORY_FILE: Optional[Path] = None
MEM_MIN = 1 << 30
MEM_MAX = 16 << 30
MEM_STEP = 256 << 20
MEM_HEADROOM = 1.5
PEAKS_KEPT = 5


@dataclass(frozen=True)
class Suite:
    repo: str
    run: str
    timeout_s: int = DEFAULT_TIMEOUT_MIN * 60
    # The command passes $AT_PYTEST_ARGS to pytest (selected test files
    # only): needed for the "new tests fail without the change" check.
    selects: bool = False
    # Time limit of the nightly full mode (AT_FULL=1); None = no full mode.
    timeout_full_s: Optional[int] = None
    # Longest wait for the shared memory budget, all waits of a run together.
    admit_s: int = DEFAULT_ADMIT_MIN * 60
    # Green needs "N passed": True / False, None = when the output is pytest's.
    counts: Optional[bool] = None
    # slow_on_change: ((path globs, slow test files), …)
    slow: tuple = ()
    # depends_on: "repo" or "repo:folder" outside this repo that the suite reads
    depends: tuple = ()

    @property
    def strict(self) -> bool:
        return self.selects if self.counts is None else self.counts


@dataclass
class Result:
    repo: str
    ok: bool
    code: Optional[int]
    seconds: float
    summary: str
    failed: list[str] = field(default_factory=list)
    tail: str = ""
    head: str = ""
    # repo-relative file -> {"run": ranges, "miss": ranges}; empty = not measured
    coverage: dict = field(default_factory=dict)
    # full mode: one record per slow file; None = not a full run
    full: Optional[list[dict]] = None
    kind: str = "tests"          # see KINDS
    waited: float = 0.0          # seconds waited for the shared memory budget
    queued: float = 0.0          # seconds waited for other suite runs
    # {"passed": n, "failed": n, "error": n, "skipped": n} over all summaries
    counts: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)      # failed id -> its error line, where printed
    dirty: bool = False          # daily run: the checkout had uncommitted changes …
    moved: bool = False          # … or changed its commit during the run
    # Task gates (test_gate.py): the failed tests that are red on the live
    # branch too, why others are not (or could not be compared), the live commit.
    known: list[str] = field(default_factory=list)
    compare: str = ""
    live: str = ""
    first_kind: str = ""         # kind of the first attempt when this is the later repeat
    last_test: str = ""          # time limit: the last test the output names
    other_red: str = ""          # the command names a reason besides failed tests
    runs: int = 0                # pytest runs that reached their final line
    warnings: list[str] = field(default_factory=list)      # AT_WARN lines, never part of the verdict

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Result":
        names = {f.name for f in fields(cls)}
        base = {"repo": "", "ok": False, "code": None, "seconds": 0.0, "summary": ""}
        return cls(**{**base, **{k: v for k, v in d.items() if k in names}})


def load(team: dict, team_dir: Optional[Path] = None) -> dict[str, Suite]:
    """repo -> Suite from team.yaml ``test_suites`` (bad entries are skipped).
    ``{team}`` in a command becomes the team folder (for a helper script there)."""
    out: dict[str, Suite] = {}
    for repo, spec in (team.get("test_suites") or {}).items():
        if isinstance(spec, str):
            spec = {"run": spec}
        if not isinstance(spec, dict) or not str(spec.get("run") or "").strip():
            log.warning("team.yaml test_suites.%s: no run command — skipped", repo)
            continue
        try:
            minutes = float(spec.get("timeout_min") or DEFAULT_TIMEOUT_MIN)
        except (TypeError, ValueError):
            minutes = DEFAULT_TIMEOUT_MIN
        full_s: Optional[int] = None
        if spec.get("timeout_full_min") is not None:
            try:
                full_s = int(float(spec["timeout_full_min"]) * 60)
                if full_s <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                full_s = None
                log.warning("team.yaml test_suites.%s: timeout_full_min %r is not a number of minutes — no full mode",
                            repo, spec["timeout_full_min"])
        admit_s = DEFAULT_ADMIT_MIN * 60
        if spec.get("admit_min") is not None:
            try:
                admit_s = int(float(spec["admit_min"]) * 60)
                if admit_s <= 0:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                admit_s = DEFAULT_ADMIT_MIN * 60
                log.warning("team.yaml test_suites.%s: admit_min %r is not a number of minutes — %d",
                            repo, spec["admit_min"], DEFAULT_ADMIT_MIN)
        counts = spec.get("counts")
        if counts is not None and not isinstance(counts, bool):
            log.warning("team.yaml test_suites.%s: counts %r is not true/false — ignored", repo, counts)
            counts = None
        cmd = " ".join(str(spec["run"]).split())
        if team_dir is not None:
            cmd = cmd.replace("{team}", shlex.quote(str(team_dir)))
        out[str(repo)] = Suite(str(repo), cmd, int(minutes * 60), bool(spec.get("selects_tests")), full_s,
                               admit_s, counts, _slow_rules(str(repo), spec.get("slow_on_change")),
                               _depends(str(repo), spec.get("depends_on")))
    return out


def _depends(repo: str, raw) -> tuple:
    if raw is None:
        return ()
    good = [d for d in raw if isinstance(d, str) and d.partition(":")[0].strip()] if isinstance(raw, list) else []
    if not good or len(good) != len(raw):
        log.warning("team.yaml test_suites.%s: depends_on is a list of \"repo\" or \"repo:folder\" — bad entries ignored",
                    repo)
    return tuple(d.strip() for d in good)


_reload_seen: dict[str, tuple] = {}
_RELOAD_LOCK = threading.Lock()
_reloaded: dict[str, dict[str, Suite]] = {}      # what the last reading gave


def reload(old: dict[str, Suite], team_dir: Path) -> dict[str, Suite]:
    """The suites of today's team.yaml, so a changed limit or command counts
    without a worker restart. Only when the file parses and still has every
    suite: a half-saved file must not silently drop one (to remove a suite,
    restart the worker). Otherwise the last good ones, with one log line per
    file state. Called from several threads: one that comes while another
    reads the file gets the new suites too, never hands back older ones."""
    with _RELOAD_LOCK:
        key = str(Path(team_dir) / "team.yaml")
        _reloaded[key] = _reload(_reloaded.get(key, old), team_dir)
        return _reloaded[key]


def _reload(old: dict[str, Suite], team_dir: Path) -> dict[str, Suite]:
    path = Path(team_dir) / "team.yaml"
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError as e:
        stamp = (str(e),)
    if _reload_seen.get(str(path)) == stamp:
        return old
    first = str(path) not in _reload_seen
    _reload_seen[str(path)] = stamp
    try:
        import yaml
        team = yaml.safe_load(path.read_text(encoding="utf-8"))
        new = load(team, team_dir) if isinstance(team, dict) else {}
    except Exception as e:  # noqa: BLE001 — unreadable, half-written, wrong shape
        log.warning("team.yaml not readable, test suites stay as they are: %s", e)
        return old
    gone = sorted(set(old) - set(new))
    if gone:
        log.warning("team.yaml no longer has test_suites %s — the old suites stay until the worker restarts",
                    ", ".join(gone))
        return old
    if new != old and not first:
        log.info("test suites reloaded from team.yaml: %s", ", ".join(sorted(new)))
    return new


def _slow_rules(repo: str, raw) -> tuple:
    """team.yaml ``slow_on_change`` -> ((globs, test files), …); bad entries are skipped."""
    out = []
    for rule in raw if isinstance(raw, list) else [raw] if raw else []:
        paths, tests = (rule.get("paths"), rule.get("tests")) if isinstance(rule, dict) else (None, None)
        paths, tests = ([v] if isinstance(v, str) else v for v in (paths, tests))
        if (not isinstance(paths, list) or not isinstance(tests, list) or not tests
                or not all(isinstance(v, str) and v.strip() for v in paths + tests)
                or any(re.search(r"\s|^-|^/", t) for t in tests)):
            log.warning("team.yaml test_suites.%s: slow_on_change entry %r needs paths and tests (repo-relative "
                        "files without spaces) — skipped", repo, rule)
            continue
        out.append((tuple(paths), tuple(tests)))
    return tuple(out)


def _glob(pattern: str) -> re.Pattern:
    """fnmatch, with ``**/`` also matching no folder at all."""
    parts = [re.sub(r"^\(\?s:(.*)\)\\[Zz]$", r"\1", fnmatch.translate(p), flags=re.S)
             for p in pattern.split("**/")]
    return re.compile("(?s:" + "(?:.*/)?".join(parts) + r")\Z")


def slow_files(suite: Suite, changed: list[str]) -> list[str]:
    """The slow test files a task that changed these files has to run."""
    out: list[str] = []
    for paths, tests in suite.slow:
        if any(_glob(p).match(f) for p in paths for f in changed):
            out += tests
        else:
            out += [t for t in tests if t in changed]
    return list(dict.fromkeys(out))


_SUITE_NAME_RE = re.compile(r"task-(live|\d+)-suite-")


def container_name(scope: str, repo: str) -> str:
    """Names the docker proxy accepts for throwaway containers (``task-…``)."""
    slug = _SLUG_RE.sub("-", (repo if repo != "." else "root").lower()).strip("-") or "repo"
    return f"task-{scope}-suite-{slug}"[:120]


def command(suite: Suite, path: Path, name: str) -> str:
    return suite.run.replace("{repo}", shlex.quote(str(path))).replace("{name}", shlex.quote(name))


def git_head(path: Path) -> str:
    r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(path), capture_output=True, text=True, timeout=60)
    return r.stdout.strip() if r.returncode == 0 else ""


@dataclass
class Parsed:
    """What a run's output says."""
    summary: str = ""
    failed: list[str] = field(default_factory=list)
    errors: dict = field(default_factory=dict)
    counts: dict = field(default_factory=dict)     # empty = no counts found
    pytest: bool = False                           # the output is pytest's
    final: int = 0                                 # number of its final lines


def _count(lines: list[str]) -> dict:
    out: dict[str, int] = {}
    for ln in lines:
        for n, what in _N_RE.findall(ln):
            out[what] = out.get(what, 0) + int(n)
    return out


def analyse(stdout: str, stderr: str = "") -> Parsed:
    """Read a run's output. pytest's own final lines count ("N passed in
    1.2s"; a command that runs pytest several times has several, all are
    kept); only without one the last line with counts, stdout before stderr
    (another runner). Failed ids come from pytest's "short test summary
    info" when there is one."""
    lines = [ln.rstrip() for ln in _ANSI_RE.sub("", stdout or "").splitlines() if ln.strip()]
    err = [ln.rstrip() for ln in _ANSI_RE.sub("", stderr or "").splitlines() if ln.strip()]
    res = Parsed()
    finals = [m.group(1) for m in map(_FINAL_RE.match, lines) if m]
    res.final = len(finals)
    res.pytest = bool(finals) or any(_PYTEST_RE.match(ln) for ln in lines)
    if finals:
        res.summary, res.counts = " | ".join(finals), _count(finals)
    else:
        line = next((ln for part in (lines, err) for ln in reversed(part) if _SUMMARY_RE.search(ln)), "")
        res.summary, res.counts = line.strip("= ").strip()[:300], _count([line])
        if not line and (lines or err):
            res.summary = (lines or err)[-1][:300]
    sections = any(_INFO_RE.match(ln) for ln in lines)
    inside = False
    for ln in lines:
        if _INFO_RE.match(ln):
            inside = True
        elif _FINAL_RE.match(ln):
            inside = False
        elif inside or not sections:
            m = _ID_RE.match(ln)
            if m:
                name, why = m.group(1), (m.group(2) or "").strip()
            elif not res.pytest and (m := _OTHER_ID_RE.match(ln)):
                name, why = m.group(1) or m.group(2), ""
            else:
                continue
            if name not in res.failed:
                res.failed.append(name)
            if why:
                res.errors.setdefault(name, why[:300])
    for m in _CONFTEST_RE.finditer(_ANSI_RE.sub("", f"{stdout or ''}\n{stderr or ''}")):
        if m.group(1) not in res.failed:
            res.failed.append(m.group(1))
            res.errors[m.group(1)] = "ImportError while loading conftest"
    return res


def parse_warnings(output: str) -> list[str]:
    """The texts of the AT_WARN lines, each once, in order."""
    texts = (" ".join(_ANSI_RE.sub("", m.group(1) or "").split())[:WARNING_CHARS]
             for m in _WARN_RE.finditer(output or ""))
    return list(dict.fromkeys(t for t in texts if t))[:WARNINGS_KEPT]


def parse(output: str, stderr: str = "") -> tuple[str, list[str]]:
    """(pytest's final line(s) or the last output line, failed test ids)."""
    p = analyse(output, stderr)
    return p.summary, p.failed


_NOW_RE = (re.compile(r"^\s*File \"(?:/app/)?([^\"]*\.py)\", line \d+,? in (test\w*)"),      # faulthandler
           re.compile(r"^(?:\[gw\d+\].*?\s)?(\S+\.py::\S+)(?:\s|$)"),                         # pytest -v
           re.compile(r"^(\S+\.py)\s+[.FEsxX]*\s*(?:\[\s*\d+%\])?$"))                          # pytest


def last_test(text: str) -> str:
    """The test a cut-off run was at, as far as its output names one: a stack
    dump first, else the last test or test file mentioned ("" = none)."""
    lines = _ANSI_RE.sub("", text or "").splitlines()
    for m in map(_NOW_RE[0].match, reversed(lines)):
        if m:
            return f"{m.group(1)}::{m.group(2)}"
    for ln in reversed(lines):
        m = _NOW_RE[1].match(ln) or _NOW_RE[2].match(ln)
        if m:
            return m.group(1)
    return ""


# A command may count more than failed tests as red (e.g. tests skipped because
# their environment is missing); it says so in a line with these words.
_OTHER_RED_RE = re.compile(r"^.*\b(?:counts as red|zählt als rot|zählen als rot)\b.*$", re.M | re.I)

LOST, CRASHED = "lost", "crashed"


def judge(suite: Suite, code: int, p: Parsed, text: str, selected: bool = False) -> tuple[bool, str, str, str]:
    """(green, kind, why a second try, note) of a run that ended by itself.
    A second try ("" = none) is for runs without a verdict only: a killed
    process, docker refusing. Red tests and broken imports stay red.
    ``selected``: the run was asked for certain test files."""
    if code == 0:
        if suite.counts is not False and (p.final or suite.strict) and (
                p.counts.get("failed") or p.counts.get("error")):
            return False, "tests", "", "rote Tests trotz Exit 0"      # e.g. a pipe hides pytest's exit code
        if suite.counts is False or p.counts.get("passed"):
            return True, "tests", "", ""
        if selected and _NONE_RE.search(text) and not p.final:
            return True, "tests", "", ""         # nothing of this repo was selected
        if p.final or (suite.strict and p.counts):
            return False, "tests", "", "kein Test bestanden"
        if p.pytest or suite.strict:
            return False, "infra", LOST, "kein Testergebnis in der Ausgabe"
        return True, "tests", "", ""             # another runner: its exit code decides
    if suite.counts is False:
        lost = code < 0 or code >= 125
        return False, "infra" if lost else "tests", LOST if lost else "", ""
    if code == 1 and _CRASH_RE.search(text):
        return False, "infra", CRASHED, "Testprozess abgestürzt"
    if code == 1 and (p.failed or p.counts):
        return False, "tests", "", ""
    if code == 2 and p.counts.get("error"):
        return False, "tests", "", "Sammeln/Import fehlgeschlagen"
    if code == 4 and _CONFTEST_RE.search(text):
        return False, "tests", "", "Sammeln/Import fehlgeschlagen"
    if code in _SETUP_RE and _SETUP_RE[code].search(text):
        # Usually the change itself; once more all the same, then it is a verdict.
        return False, "infra", CRASHED, "pytest startet nicht (conftest/Konfiguration)"
    if code == 5 and p.final:
        return False, "tests", "", "kein Test gelaufen"
    return False, "infra", LOST, ""


def _kill(name: str) -> None:
    """Stop and remove the suite's containers: ``{name}`` and any ``{name}-…``
    (a command may run several, e.g. one per sub-folder with its own image).
    ``-a`` and ``rm -f``: a run cut off between create and start stays
    "Created" for good otherwise (``--rm`` only acts on a container that ran)."""
    try:
        r = subprocess.run(["docker", "ps", "-aq", "--filter", f"name=^/{name}"],
                           capture_output=True, text=True, timeout=60)
        ids = r.stdout.split() if r.returncode == 0 else []
        subprocess.run(["docker", "rm", "-f", "-v", *(ids or [name])], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pass


PROJECT = ""                 # set by the worker


def _suite_labels(inherited: str) -> str:
    """Labels for the containers of a suite run: marked as such, with the
    task, but without the stage in whose environment the gate runs."""
    keep = [p for p in inherited.split(",") if p.startswith(("at.project=", "at.task="))]
    if PROJECT and not any(p.startswith("at.project=") for p in keep):
        keep.append(f"at.project={PROJECT}")
    return ",".join([*keep, "at.suite=1"])


def own_leftovers(containers: Iterable, project: str) -> list:
    """Containers of this project's suite runs (``container_name``, also their
    helpers ``…-pg``). Only for a worker that just started: it has no run
    yet, so whatever is there belongs to one that was cut off (KILL, power).
    What a stage or a chat started itself lacks ``at.suite`` and stays."""
    return [c for c in containers if _SUITE_NAME_RE.match(c.name) and c.labels.get("at.project") == project
            and "at.suite" in c.labels]


def remove(ids: list[str]) -> bool:
    r = subprocess.run(["docker", "rm", "-f", "-v", *ids], capture_output=True, text=True, timeout=120)
    return r.returncode == 0


# The worker is shutting down: whoever waits for a suite waits until the
# process ends. A run started now would lose its script a moment later and
# leave its containers behind (seen 2026-12-26: a test database ran for hours).
STOPPING = threading.Event()

_active = 0
_active_lock = threading.Lock()


def active() -> int:
    """Suite runs asked for and not finished, the waiting ones included."""
    return _active


@contextmanager
def _counted() -> Iterator[None]:
    global _active
    with _active_lock:
        _active += 1
    try:
        yield
    finally:
        with _active_lock:
            _active -= 1


# One suite at a time per worker (tasks' gates and the daily run alike):
# parallel runs — several tasks checking their starting point at once, each
# with a big ML suite — filled the shared memory slice, the kernel killed test
# processes and healthy suites came back red (2026-11-27).
PRIO_TASK, PRIO_LIVE = 0, 1
QUEUE_MAX_WAIT_S = 45 * 60


class _Queue:
    """Whose turn it is to run a suite: task gates before the daily run, in
    order of arrival; whoever waited ``max_wait_s`` goes first, so a busy
    night cannot starve the daily run."""

    def __init__(self, max_wait_s: Optional[float] = None):
        self._cond = threading.Condition()
        self._waiting: list[tuple] = []        # (priority, number, since, what)
        self._n = 0
        self._running: Optional[str] = None
        self._max_wait_s = max_wait_s

    def _next(self) -> tuple:
        limit = QUEUE_MAX_WAIT_S if self._max_wait_s is None else self._max_wait_s
        now = time.monotonic()
        late = [t for t in self._waiting if now - t[2] >= limit]
        return min(late, key=lambda t: t[1]) if late else min(self._waiting, key=lambda t: t[:2])

    @contextmanager
    def turn(self, what: str, priority: int = PRIO_TASK,
             on_wait: Optional[Callable[[str], None]] = None) -> Iterator[float]:
        """Wait for the turn, yield the seconds waited. ``on_wait`` is called
        once, with what is ahead, when it is not our turn right away."""
        since = time.monotonic()
        with self._cond:
            self._n += 1
            me = (priority, self._n, since, what)
            self._waiting.append(me)
            free = not STOPPING.is_set() and self._running is None and self._next() is me
            ahead = [] if free else ([self._running] if self._running else []) + [
                t[3] for t in sorted(self._waiting, key=lambda t: t[:2]) if t[:2] < me[:2]]
            if free:
                self._take(me)
        if not free:
            try:
                if on_wait and ahead:
                    on_wait(", ".join(ahead))
            except Exception as e:  # noqa: BLE001 — a note, never a reason not to test
                log.warning("queue note failed: %s", e)
            with self._cond:
                try:
                    while STOPPING.is_set() or self._running is not None or self._next() is not me:
                        self._cond.wait(5)
                except BaseException:
                    self._waiting.remove(me)
                    self._cond.notify_all()
                    raise
                self._take(me)
        try:
            yield time.monotonic() - since
        finally:
            with self._cond:
                self._running = None
                self._cond.notify_all()

    def _take(self, me: tuple) -> None:
        self._waiting.remove(me)
        self._running = me[3]


_QUEUE = _Queue()


@dataclass(frozen=True)
class Caller:
    """Who runs suites right now: for the queue and the history."""
    gate: str = ""                       # baseline | end | apply | live
    task: Optional[int] = None
    priority: int = PRIO_TASK
    on_wait: Optional[Callable[[str], None]] = None


_CALLER: ContextVar[Caller] = ContextVar("suite_caller", default=Caller())


@contextmanager
def caller(gate: str, task: Optional[int] = None, priority: int = PRIO_TASK,
           on_wait: Optional[Callable[[str], None]] = None) -> Iterator[None]:
    """Every ``run`` inside belongs to this gate / task."""
    token = _CALLER.set(Caller(gate, task, priority, on_wait))
    try:
        yield
    finally:
        _CALLER.reset(token)


def note_wait(ahead: str) -> None:
    """Tell the current caller's chat what it waits for."""
    on_wait = _CALLER.get().on_wait
    if on_wait is None:
        return
    try:
        on_wait(ahead)
    except Exception as e:  # noqa: BLE001 — a note, never a reason not to test
        log.warning("queue note failed: %s", e)


def abnormal(res: "Result") -> bool:
    """Ended without a test verdict (killed, time limit, crashed runner)."""
    return not res.ok and res.kind != "tests"


def run(suite: Suite, path: Path, name: str, env: Optional[dict] = None,
        coverage: bool = False, full: bool = False, full_only: bool = False) -> Result:
    """Run one suite (queued per worker); never raises. A run without a
    verdict (``judge``) is repeated once, with the configured memory limit
    instead of the measured one and without coverage; time limits are not
    repeated, that would double them. ``coverage``: ask the command for line
    coverage (``AT_COVERAGE=1``; a command that ignores it just reports none).
    ``full``: full mode, if the suite has one; the repeat then covers the
    normal run only, the slow files keep their first result. ``full_only``:
    only the slow files — not queued, tasks go on meanwhile (each container
    waits for its own memory), and never repeated."""
    with _counted():
        return _run(suite, path, name, env, coverage, full, full_only)


def _run(suite: Suite, path: Path, name: str, env: Optional[dict], coverage: bool, full: bool,
         full_only: bool) -> Result:
    me = _CALLER.get()
    full = (full or full_only) and suite.timeout_full_s is not None
    full_only = full_only and full
    if full_only:
        res, tries = _run_tries(suite, path, name, env, coverage, True, True)
    else:
        what = suite.repo + (f" (Task #{me.task})" if me.task is not None else
                             " (täglicher Lauf)" if me.gate == "live" else "")
        with _QUEUE.turn(what, me.priority, me.on_wait) as queued:
            res, tries = _run_tries(suite, path, name, env, coverage, full, False)
        res.queued = round(queued, 1)
    record_history(res, me, "full" if full_only else "default+full" if full else
                   "selected" if (env or {}).get("AT_PYTEST_ARGS") else "default", tries)
    return res


def _run_tries(suite: Suite, path: Path, name: str, env: Optional[dict], coverage: bool,
               full: bool, full_only: bool) -> tuple[Result, int]:
    first, again = _run_once(suite, path, name, env, coverage=coverage, full=full, full_only=full_only)
    if not again or full_only:
        return first, 1
    log.warning("suite %s ended abnormally (exit %s, %r) — running it once more",
                suite.repo, first.code, first.summary[:120])
    res, again = _run_once(suite, path, name, env, adaptive=False)   # configured limit: maybe it was memory
    res.seconds = round(res.seconds + first.seconds, 1)
    res.waited = round(res.waited + first.waited, 1)
    if again == CRASHED:
        res.kind = "tests"               # again, with all its memory: the code does it
    elif abnormal(res):
        res.tail = (f"(zweiter Versuch; der erste endete ebenfalls ohne Ergebnis, Exit {first.code})\n"
                    + res.tail)
    if first.full is not None:
        slow = Result(suite.repo, full_green(first.full), 0 if full_green(first.full) else 1, 0.0, "",
                      _full_failures(first.full), first.tail, first.head, full=first.full,
                      kind=_full_kind(first.full), warnings=first.warnings)
        res = merge_full(res, slow)
    return res, 2


def merge_full(default: Result, slow: Result) -> Result:
    """One result from the normal run and the slow files' own run: green only
    when both are. A red test in either part makes it a test verdict."""
    red = [r for r in (default, slow) if not r.ok]
    res = Result(**{f.name: getattr(default, f.name) for f in fields(Result)})
    res.ok = not red
    res.full = slow.full
    res.warnings = list(dict.fromkeys(default.warnings + slow.warnings))
    res.seconds = round(default.seconds + slow.seconds, 1)
    res.waited = round(default.waited + slow.waited, 1)
    res.dirty = default.dirty or slow.dirty
    res.moved = default.moved or slow.moved or bool(default.head and slow.head and default.head != slow.head)
    if red:
        res.code = red[0].code
        res.kind = "tests" if any(r.kind == "tests" for r in red) else red[0].kind
        res.failed = list(dict.fromkeys(slow.failed + default.failed))
        res.errors = {**slow.errors, **default.errors}
        res.tail = "\n".join(r.tail for r in red if r.tail)
        if not slow.ok and slow.summary and slow.summary != default.summary:
            res.summary = " · ".join(s for s in (default.summary, slow.summary) if s)
    return res


def parse_full(output: str) -> list[dict]:
    """The AT_FULL_RESULT lines: file, marker and its key=value fields."""
    out = []
    for m in _FULL_RE.finditer(output or ""):
        rec: dict = {"file": m.group(2), "marker": m.group(3)}
        for k, sep, v in (p.partition("=") for p in m.group(4).split()):
            if sep:
                rec[k] = int(v) if re.fullmatch(r"-?\d+", v) else v
        out.append(rec)
    return out


def full_green(full: list[dict]) -> bool:
    return bool(full) and all(f.get("rc") == 0 for f in full)


def full_text(full: list[dict]) -> str:
    """"Vollmodus 7/8 Dateien grün, 58 min"."""
    if not full:
        return "Vollmodus ohne Ergebnis"
    green = sum(f.get("rc") == 0 for f in full)
    secs = sum(f[k] for f in full for k in ("dur", "wait") if isinstance(f.get(k), int))
    return f"Vollmodus {green}/{len(full)} Dateien grün, {secs / 60:.0f} min"


def _full_failures(full: list[dict]) -> list[str]:
    out = []
    for f in full:
        if f.get("rc") == 0:
            continue
        why = str(f.get("error") or "") or ("Speicher, Exit 137" if f.get("rc") == 137 else "")
        if not why and f.get("strict_skips"):
            why = f"{f['strict_skips']} Tests übersprungen, weil die Umgebung fehlt"
        elif not why and f.get("passed") == 0:
            why = "kein Test bestanden"
        where = "Vollmodus-Vorbereitung" if f["file"] == "-" else f"{f['file']} [{f['marker']}]"
        out.append(f"{where}: {why or 'rot'}")
    return out


def _full_kind(full: list[dict]) -> str:
    """Why the slow files are not green: nothing reported, no file failed on
    its tests but some never got their memory, or a real failure."""
    red = [f for f in full if f.get("rc") != 0]
    if not full:
        return "infra"
    return "admission" if red and all(f.get("error") == "admit-timeout" for f in red) else "tests"


def _load_memory() -> dict:
    try:
        data = json.loads(MEMORY_FILE.read_text(encoding="utf-8")) if MEMORY_FILE else {}
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _peaks(rec: dict) -> list[int]:
    raw = rec.get("peaks")
    return [int(p) for p in raw if isinstance(p, (int, float)) and p > 0] if isinstance(raw, list) else []


def memory_for(peaks: list[int]) -> int:
    """Limit for the next run: headroom over the highest recent peak,
    rounded up to MEM_STEP, within [MEM_MIN, MEM_MAX]."""
    need = int(max(peaks) * MEM_HEADROOM)
    need = -(-need // MEM_STEP) * MEM_STEP
    return min(max(need, MEM_MIN), MEM_MAX)


def memory_plan() -> str:
    """``AT_SUITE_MEMORY`` value: "<key>=<MiB>m …" for every measured key."""
    out = []
    for key, rec in sorted(_load_memory().items()):
        peaks = _peaks(rec)
        if peaks:
            out.append(f"{key}={memory_for(peaks) >> 20}m")
    return " ".join(out)


def record_peaks(output: str) -> dict[str, int]:
    """Store the peaks a run reported; returns them."""
    found = {m.group(1): int(m.group(2)) for m in _PEAK_RE.finditer(output or "") if int(m.group(2)) > 0}
    if found and MEMORY_FILE:
        data = _load_memory()
        for key, peak in found.items():
            rec = data.setdefault(key, {})
            rec["peaks"] = (_peaks(rec) + [peak])[-PEAKS_KEPT:]
            rec["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = MEMORY_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            tmp.replace(MEMORY_FILE)
        except OSError as e:
            log.warning("suite memory peaks not saved: %s", e)
    return found


@dataclass
class _Ended:
    out: str
    err: str
    code: Optional[int]           # None = stopped by us
    stop: str = ""                # "timeout" | "admission"
    waited: float = 0.0


class _Clock:
    """The run's time without the waits for memory (see "Clock" above)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        self._since: Optional[float] = None
        self._waited = 0.0

    def line(self, line: str) -> None:
        mark = line.strip()
        if mark not in (WAITING, STARTED):
            return
        with self._lock:
            now = time.monotonic()
            if mark == WAITING and self._since is None:
                self._since = now
            elif mark == STARTED and self._since is not None:
                self._waited += now - self._since
                self._since = None

    def read(self) -> tuple[float, float]:
        """(seconds run, seconds waited)"""
        with self._lock:
            now = time.monotonic()
            waited = self._waited + (now - self._since if self._since is not None else 0.0)
            return now - self._t0 - waited, waited


READ_GRACE_S = 10      # output still open after the command ended (a stray child)


def _execute(cmd: str, env: dict, timeout_s: float, name: str, grace_s: float,
             admit_s: float = DEFAULT_ADMIT_MIN * 60) -> _Ended:
    """Run the command and read its output as it comes. On a limit the whole
    process group gets TERM — a command may clean up its own containers —
    and KILL after ``grace_s``."""
    p = subprocess.Popen(["bash", "-c", cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         errors="replace", env=env, start_new_session=True)
    clock = _Clock()
    out: list[str] = []
    err: list[str] = []

    def read(stream, into: list[str], watch: bool) -> None:
        try:
            for line in stream:
                into.append(line)
                if watch:
                    clock.line(line)
        except (OSError, ValueError):      # closed under us after a KILL
            pass

    readers = [threading.Thread(target=read, args=a, daemon=True)
               for a in ((p.stdout, out, True), (p.stderr, err, False))]
    for t in readers:
        t.start()

    def signal_group(sig: int) -> None:
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def finished(within: float) -> bool:
        """Command ended and its output is read to the end."""
        end = time.monotonic() + within
        try:
            p.wait(timeout=max(within, 0))
        except subprocess.TimeoutExpired:
            return False
        for t in readers:
            t.join(max(end - time.monotonic(), 0))
        return not any(t.is_alive() for t in readers)

    stop = ""
    try:
        while True:
            ran, waited = clock.read()
            if waited >= admit_s:
                stop = "admission"
            elif ran >= timeout_s:
                stop = "timeout"
            if stop:
                break
            try:
                p.wait(timeout=min(0.5, max(min(timeout_s - ran, admit_s - waited), 0.01)))
                break
            except subprocess.TimeoutExpired:
                pass
        waited = clock.read()[1]
        if stop:
            signal_group(signal.SIGTERM)
            if not finished(grace_s):
                signal_group(signal.SIGKILL)
                finished(READ_GRACE_S)
            _kill(name)
        elif not finished(READ_GRACE_S):
            signal_group(signal.SIGKILL)
            finished(READ_GRACE_S)
    except BaseException:
        signal_group(signal.SIGKILL)
        p.wait()
        raise
    for t, stream in zip(readers, (p.stdout, p.stderr)):
        if not t.is_alive():
            stream.close()
    return _Ended("".join(out), "".join(err), None if stop else p.returncode, stop, waited)


def _run_once(suite: Suite, path: Path, name: str, env: Optional[dict] = None,
              adaptive: bool = True, coverage: bool = False, full: bool = False,
              full_only: bool = False) -> tuple[Result, str]:
    """(result, why a second try makes sense or "" — see ``judge``)"""
    head = ""
    try:
        head = git_head(path)
    except (OSError, subprocess.SubprocessError):
        pass
    # A leftover with the same name (an earlier run cut off between create
    # and start stays "Created") makes docker refuse at once: exit 125, no
    # test ran, and every retry fails the same way (seen 2026-12-01).
    _kill(name)
    t0 = time.monotonic()
    cmd = command(suite, path, name)
    limit = suite.timeout_full_s if full and suite.timeout_full_s else suite.timeout_s
    # The slow files' containers each have their own limit (AT_FULL_ADMIT_TIMEOUT).
    admit = max(suite.admit_s, limit) if full else suite.admit_s
    # What the worker decides per run never leaks in from its own environment.
    run_env = {k: v for k, v in os.environ.items() if k not in ("AT_PYTEST_ARGS", "AT_SLOW_FILES")}
    run_env.update(env or {})
    run_env["AT_DOCKER_LABELS"] = _suite_labels(run_env.get("AT_DOCKER_LABELS", ""))
    for k in ("AT_SUITE_MEMORY", "AT_COVERAGE", "AT_FULL", "AT_FULL_ONLY"):
        run_env.pop(k, None)
    if coverage:
        run_env["AT_COVERAGE"] = "1"
    if full:
        run_env["AT_FULL"] = "1"
        run_env.setdefault("AT_FULL_ADMIT_TIMEOUT", str(FULL_ADMIT_TIMEOUT_S))
    if full_only:
        run_env["AT_FULL_ONLY"] = "1"
    plan = memory_plan() if adaptive else ""
    if plan:
        run_env["AT_SUITE_MEMORY"] = plan
    try:
        end = _execute(cmd, run_env, limit, name, STOP_GRACE_FULL_S if full else STOP_GRACE_S, admit)
    except Exception as e:  # noqa: BLE001 — not startable: no verdict, never an exception
        log.exception("suite %s not startable", suite.repo)
        text = f"Suite nicht startbar: {e}"
        return Result(suite.repo, False, None, round(time.monotonic() - t0, 1), text, tail=text, head=head,
                      full=[] if full else None, kind="infra"), ""

    cov: dict = {}
    if end.code is not None:
        record_peaks(end.out)
        cov = parse_coverage(end.out)
    clean = lambda s: _CLOCK_RE.sub("", _COV_RE.sub("", _PEAK_RE.sub("", s)))  # noqa: E731
    # Warnings go before anything is read from the output: their words are no verdict.
    out, err = _WARN_RE.sub("", clean(end.out)), clean(end.err)
    text = out + (("\n" + err) if err else "")
    if end.stop == "timeout":
        text += f"\nZeitüberschreitung nach {limit / 60:.0f} min — abgebrochen."
    elif end.stop:
        text += f"\nNach {admit / 60:.0f} min Warten kein Speicher frei — abgebrochen."
    tail = "\n".join(text.strip().splitlines()[-TAIL_LINES:])

    code = end.code
    mark = _DEFAULT_RC_RE.search(out) if full else None
    skipped = bool(mark and "AT_FULL_ONLY" in mark.group(0))
    parsed = analyse(out, err)
    # In full mode the suite's verdict is the normal run's, not the last slow file's.
    part = analyse(out[:mark.start()]) if mark else parsed
    note, again, results = "", "", None
    if code is None:
        ok, kind = False, end.stop
    elif skipped:
        ok, kind = True, "tests"
    else:
        rc = int(mark.group(1)) if mark else code
        ok, kind, again, note = judge(suite, rc, part, out[:mark.start()] if mark else text,
                                      bool(run_env.get("AT_PYTEST_ARGS")))
    summary = "" if skipped else part.summary
    failed = parsed.failed
    if full:
        results = parse_full(out)
        slow_ok = full_green(results)
        if code is None:
            if any(f.get("rc") != 0 and f.get("error") != "admit-timeout" for f in results):
                kind = "tests"              # red before the time was up
        elif ok and not slow_ok:
            kind = _full_kind(results)
        elif ok and code not in (0, 1):
            kind = "infra"
        ok = ok and slow_ok and code == 0
        if code is not None and mark and not skipped and code in (0, 1) and int(mark.group(1)) not in (0, 1):
            code = int(mark.group(1))       # a crashed normal run stays recognisable
        failed = (_full_failures(results) if results else ["Vollmodus: keine Datei gemeldet"]) + failed
        errors = [ln for ln in _ERROR_RE.findall(out) if ln not in tail]
        tail = "\n".join(errors[-10:] + [tail])
        if skipped:
            summary = full_text(results)
    if code == 0 and not ok:
        code = 1
    if note:
        summary = f"{note}: {summary}" if summary else note
    if end.stop == "timeout":
        summary = f"{summary} — Zeitlimit {limit / 60:.0f} min erreicht".strip(" —") if summary else \
            f"Zeitlimit {limit / 60:.0f} min erreicht"
    elif end.stop:
        summary = f"kein Speicher frei (nach {admit / 60:.0f} min Warten)"
    res = Result(suite.repo, ok, code, round(time.monotonic() - t0, 1), summary, [] if ok else failed, tail, head,
                 cov, results, kind, round(end.waited, 1), 0.0, part.counts, {} if ok else parsed.errors)
    res.runs = parsed.final
    res.warnings = parse_warnings(end.out)
    if end.stop == "timeout":
        res.last_test = last_test(text)[:300]
    other = _OTHER_RED_RE.search(text)
    res.other_red = other.group(0).strip()[:300] if other and not ok else ""
    log.info("suite %s (%s): %s in %.0fs — %s%s", suite.repo, path, "green" if res.ok else f"RED ({kind})",
             res.seconds, summary, f" · {full_text(results)}" if results is not None else "")
    return res, again


_HISTORY_LOCK = threading.Lock()


def record_history(res: Result, who: Caller, mode: str, tries: int = 1) -> None:
    """One line per suite run: numbers and ids only, no output (it could
    carry data that does not belong in a long-lived file). Never raises."""
    if HISTORY_FILE is None:
        return
    try:
        line = json.dumps({
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "gate": who.gate, "task": who.task, "repo": res.repo,
            "head": res.head, "mode": mode, "ok": res.ok, "kind": res.kind, "code": res.code, "tries": tries,
            "seconds": res.seconds, "waited": res.waited, "queued": res.queued, "counts": res.counts,
            "failed_n": len(res.failed), "failed": [f[:300] for f in res.failed[:HISTORY_FAILED]],
        }, ensure_ascii=False) + "\n"
        with _HISTORY_LOCK:
            HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(HISTORY_FILE, "a", encoding="utf-8") as f:
                f.write(line)
            if HISTORY_FILE.stat().st_size > HISTORY_MAX_BYTES:
                keep, size = [], 0
                for old in reversed(HISTORY_FILE.read_text(encoding="utf-8", errors="replace").splitlines(True)):
                    size += len(old.encode())
                    if size > HISTORY_MAX_BYTES // 2:
                        break
                    keep.append(old)
                tmp = HISTORY_FILE.with_suffix(".tmp")
                tmp.write_text("".join(reversed(keep)), encoding="utf-8")
                tmp.replace(HISTORY_FILE)
    except Exception as e:  # noqa: BLE001 — a record, never a reason to change a verdict
        log.warning("suite history not written: %s", e)


def read_history(control: Path) -> list[dict]:
    """The recorded runs, oldest first; unreadable lines are left out."""
    out = []
    try:
        lines = (control / "suites" / "history.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for ln in lines:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def week_stats(history: list[dict], cutoff: datetime) -> list[dict]:
    """Per repo since ``cutoff``: runs, red ones (a test failed), runs without
    a verdict, and the unstable tests: red and, on the same commit in the same
    mode, green in another run. The repo with the most trouble comes first."""
    per: dict[str, dict] = {}
    seen: dict[tuple, dict] = {}
    for r in history:
        try:
            if datetime.fromisoformat(str(r.get("at"))) < cutoff:
                continue
        except (ValueError, TypeError):
            continue
        repo, ok, kind = str(r.get("repo")), bool(r.get("ok")), r.get("kind")
        st = per.setdefault(repo, {"repo": repo, "runs": 0, "red": 0, "none": 0, "flaky": set()})
        st["runs"] += 1
        if not ok and kind != "tests":
            st["none"] += 1
            continue
        st["red"] += not ok
        if not r.get("head"):
            continue
        one = seen.setdefault((repo, r["head"], r.get("mode")), {"green": False, "failed": set()})
        one["green"] |= ok
        one["failed"] |= set(r.get("failed") or [] if not ok else [])
    for (repo, _, _), one in seen.items():
        if one["green"]:
            per[repo]["flaky"] |= one["failed"]
    return sorted(({**st, "flaky": sorted(st["flaky"])} for st in per.values()),
                  key=lambda s: (-len(s["flaky"]), -(s["red"] + s["none"]) / s["runs"], s["repo"]))


def week_lines(stats: list[dict]) -> str:
    return "\n".join(
        f"- {s['repo']}: {s['runs']} Läufe, {s['red']} rot ({100 * s['red'] / s['runs']:.0f} %)"
        + (f", {s['none']} ohne Ergebnis" if s["none"] else "")
        + (f"; mal rot, mal grün auf demselben Commit: {', '.join(s['flaky'][:5])}"
           + (f" und {len(s['flaky']) - 5} weitere" if len(s["flaky"]) > 5 else "") if s["flaky"] else "")
        for s in stats) or "(keine Läufe)"


def run_many(suites: dict[str, Suite], paths: dict[str, Path], scope: str,
             env: Optional[dict] = None, coverage: bool = False, full: bool = False) -> list[Result]:
    """Run the suites of the given repos one after another (sorted; never two
    at once in this worker, see ``_Queue``)."""
    return [run(suites[r], paths[r], container_name(scope, r), env, coverage, full)
            for r in sorted(paths) if r in suites]


# ---- line coverage -----------------------------------------------------------

def to_ranges(lines) -> list:
    """Sorted line numbers as compact ranges: [1, [3, 7], 9]."""
    out: list = []
    for n in sorted(set(int(x) for x in lines)):
        last = out[-1] if out else None
        if isinstance(last, list) and last[1] == n - 1:
            last[1] = n
        elif isinstance(last, int) and last == n - 1:
            out[-1] = [last, n]
        else:
            out.append(n)
    return out


def from_ranges(ranges) -> set[int]:
    out: set[int] = set()
    for r in ranges or []:
        if isinstance(r, list) and len(r) == 2:
            out.update(range(int(r[0]), int(r[1]) + 1))
        else:
            out.add(int(r))
    return out


def ranges_text(lines) -> str:
    return ", ".join(f"{r[0]}-{r[1]}" if isinstance(r, list) else str(r) for r in to_ranges(lines))


def parse_coverage(output: str) -> dict:
    """Merge the AT_COVERAGE lines of a run (one per subdir) into
    repo-relative file -> {"run": ranges, "miss": ranges}."""
    out: dict = {}
    for m in _COV_RE.finditer(output or ""):
        sub = m.group(2).strip("/")
        try:
            data = json.loads(m.group(3))
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        for f, v in data.items():
            if not (isinstance(v, list) and len(v) == 2):
                continue
            rel = posixpath.normpath(f if sub in ("", ".") else f"{sub}/{f}")
            old = out.get(rel)
            run_, miss = from_ranges(v[0]), from_ranges(v[1])
            if old:   # the same file measured by two subdir runs: executed in either counts
                run_ |= from_ranges(old["run"])
                miss = (miss | from_ranges(old["miss"])) - run_
            out[rel] = {"run": to_ranges(run_), "miss": to_ranges(miss)}
    return out


def diff_coverage(cov: dict, changed: dict[str, set[int]]) -> dict:
    """How many changed code lines the tests executed. ``changed``: file ->
    changed line numbers (new side). Only lines that are statements count;
    a changed file the run did not measure at all counts as not executed."""
    covered = relevant = 0
    uncovered: dict[str, str] = {}
    unmeasured: list[str] = []
    for f, lines in sorted(changed.items()):
        rec = cov.get(f)
        if rec is None:
            unmeasured.append(f)
            continue
        run_, miss = from_ranges(rec["run"]), from_ranges(rec["miss"])
        rel = lines & (run_ | miss)
        hit = lines & run_
        relevant += len(rel)
        covered += len(hit)
        if rel - hit:
            uncovered[f] = ranges_text(rel - hit)
    pct = round(100.0 * covered / relevant, 1) if relevant else None
    return {"pct": pct, "covered": covered, "relevant": relevant,
            "uncovered": uncovered, "unmeasured": unmeasured}


def coverage_totals(cov: dict, is_test=None) -> dict:
    """Repo summary: total pct and the files with the most unexecuted
    statements (tests themselves excluded via ``is_test``)."""
    files = []
    stm = hit = 0
    for f, rec in cov.items():
        if is_test and is_test(f):
            continue
        r, m = len(from_ranges(rec["run"])), len(from_ranges(rec["miss"]))
        if r + m == 0:
            continue
        stm += r + m
        hit += r
        files.append([f, r + m, round(100.0 * r / (r + m), 1)])
    files.sort(key=lambda x: (-(x[1] - x[1] * x[2] / 100), x[0]))
    return {"pct": round(100.0 * hit / stm, 1) if stm else None, "statements": stm, "files": files}


DIFF_MIN_DEFAULT = 80.0


def diff_min(team: dict) -> float:
    """``test_coverage: {diff_min: 80}`` — share (%) of the changed code lines
    the tests must execute; below it the reviewer gets a finding. 0 = off."""
    cfg = team.get("test_coverage") or {}
    try:
        return min(max(float(cfg.get("diff_min", DIFF_MIN_DEFAULT)), 0.0), 100.0)
    except (TypeError, ValueError):
        return DIFF_MIN_DEFAULT


COVERAGE_KEPT_DAYS = 60
COVERAGE_TOP_FILES = 40


def coverage_path(control: Path) -> Path:
    return control / "suites" / "coverage.json"


def load_coverage(control: Path) -> dict:
    try:
        return json.loads(coverage_path(control).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_coverage(control: Path, results: list[Result], is_test=None, day: Optional[str] = None) -> dict:
    """After the daily run: per repo the total, the history and the files
    with the most unexecuted code (what the test scout reads)."""
    day = day or time.strftime("%Y-%m-%d")
    data = load_coverage(control)
    for r in results:
        if not r.coverage:
            continue
        t = coverage_totals(r.coverage, is_test)
        if t["pct"] is None:
            continue
        rec = data.setdefault(r.repo, {})
        hist = [h for h in rec.get("history") or [] if h and h[0] != day]
        rec["history"] = (hist + [[day, t["pct"]]])[-COVERAGE_KEPT_DAYS:]
        rec.update({"day": day, "pct": t["pct"], "statements": t["statements"],
                    "files": t["files"][:COVERAGE_TOP_FILES]})
    p = coverage_path(control)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
    except OSError as e:
        log.warning("coverage not saved: %s", e)
    return data


def coverage_text(data: dict, top: int = 12) -> str:
    """Readable summary for a prompt (scouts with ``coverage: true``)."""
    if not data:
        return ""
    parts = []
    for repo, rec in sorted(data.items(), key=lambda kv: (kv[1].get("pct") or 0)):
        hist = rec.get("history") or []
        trend = ""
        if len(hist) > 1:
            old = hist[-8] if len(hist) >= 8 else hist[0]
            trend = f", {old[0]}: {old[1]} %"
        parts.append(f"### {repo}: {rec.get('pct')} % of {rec.get('statements')} statements "
                     f"executed by the suite (measured {rec.get('day')}{trend})")
        for f, n, pct in (rec.get("files") or [])[:top]:
            parts.append(f"- {f}: {pct} % of {n}")
    return "\n".join(parts)


def all_green(results: list[Result]) -> bool:
    return all(r.ok for r in results)


def _took(r: Result) -> str:
    waits = [f"{n:.0f} s {what}" for n, what in ((r.queued, "in der Schlange"), (r.waited, "Warten auf Speicher"))
             if n >= 60]
    return f"{r.seconds:.0f} s" + (f"; {', '.join(waits)}" if waits else "")


def short(results: list[Result]) -> str:
    """One line per repo for the chat."""
    return "\n".join(f"{('⚠️' if r.known else '✅') if r.ok else '❌'} {r.repo}: {r.summary or ('grün' if r.ok else 'rot')}"
                     f" ({_took(r)})" + (f" · {full_text(r.full)}" if r.full is not None
                                         and full_text(r.full) not in r.summary else "")
                     for r in results)


KIND_TEXT = {
    "timeout": "**Zeitlimit erreicht, nicht zu Ende gemessen** — kein Testfehler: zu langsam, überlastet "
               "oder ein hängender Test",
    "admission": "**nicht gelaufen, kein Speicher frei** — das ist kein Testfehler",
    "infra": "**ohne Testergebnis beendet** (abgebrochen, z. B. Speicher) — "
             "das ist kein Testfehler, sondern ein Problem der Ausführung",
}


def failed_lines(r: Result, limit: int = MAX_FAILED) -> list[str]:
    """The failed tests with their error line, cut for display."""
    known = set(r.known)
    out = [t + (f" — {r.errors[t][:160]}" if r.errors.get(t) else "")
           + (" (schon auf dem Live-Stand rot)" if t in known and not r.ok else "") for t in r.failed[:limit]]
    if len(r.failed) > limit:
        out.append(f"… und {len(r.failed) - limit} weitere")
    return out


def report(results: list[Result], tail: bool = True) -> str:
    """Readable report; failing repos with their failed tests (and output tail)."""
    parts = [short(results)]
    for r in results:
        if r.ok and r.known:
            parts.append(f"\n**{r.repo}** — nur Tests rot, die mit demselben Fehler auch auf dem Live-Stand rot "
                         "sind (nicht durch diesen Task):\n" + "\n".join(f"- {t}" for t in failed_lines(r)))
        if r.ok:
            continue
        block = f"\n**{r.repo}** — Exit {r.code if r.code is not None else '–'}"
        if abnormal(r):
            block += " — " + KIND_TEXT.get(r.kind, KIND_TEXT["infra"])
            if r.first_kind:
                block += " (auch beim zweiten Versuch)"
            if r.last_test:
                block += f"\nZuletzt lief: {r.last_test}"
        if r.compare:
            block += f"\n{r.compare}"
        if r.failed:
            block += "\n" + "\n".join(f"- {t}" for t in failed_lines(r))
        if tail and r.tail:
            block += "\n```\n" + r.tail[-2500:] + "\n```"
        parts.append(block)
    return "\n".join(parts)


def evidence(results: list[Result]) -> dict:
    """What the backend's stage gate reads (``tasks/db.complete_stage``)."""
    return {"ok": all_green(results),
            "repos": {r.repo: {"ok": r.ok, "summary": r.summary, "failed": r.failed[:MAX_FAILED],
                               "failed_n": len(r.failed), "head": r.head, "kind": r.kind, "waited": r.waited,
                               "known": r.known[:MAX_FAILED], "known_n": len(r.known), "compare": r.compare,
                               "first_kind": r.first_kind, "last_test": r.last_test}
                      for r in results},
            "report": report(results)[:6000]}


# ---- daily run on the live checkout ----------------------------------------

# Every message about a test run says which run it was: the first words of the
# title (channel, push) or of the line in the task's log.
RUN_NIGHT = "🌙 Nachtlauf"
RUN_LATE = "🌙 Nachtlauf (tagsüber nachgeholt)"
RUN_MANUAL = "🧪 Testlauf von Hand"
RUN_TASK = "🧪 Normaler Testlauf"

def live_config(team: dict) -> dict:
    cfg = team.get("test_suites_live") or {}
    try:
        hour = int(cfg.get("hour", 3))
    except (TypeError, ValueError):
        hour = 3
    return {"hour": min(max(hour, 0), 23), "channel": str(cfg.get("channel") or "").strip()}


def live_state_path(control: Path) -> Path:
    return control / "suites" / "live.json"


def load_live_state(control: Path) -> dict:
    try:
        return json.loads(live_state_path(control).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_live_state(control: Path, st: dict) -> None:
    p = live_state_path(control)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def live_due(state: dict, hour: int, now: Optional[time.struct_time] = None) -> bool:
    """Once per local day, from ``hour`` on (also catches up after a restart).
    ``day`` = the day the last nightly run *started*; a manual run
    (``<control>/suites/live.run``) does not set it."""
    now = now or time.localtime()
    today = time.strftime("%Y-%m-%d", now)
    return state.get("day") != today and now.tm_hour >= hour


def live_full(hour: int, manual: bool, now: Optional[time.struct_time] = None) -> bool:
    """Slow tests only at night: not for the button, and not when the run is
    caught up later (a restart by day) — they take hours."""
    now = now or time.localtime()
    return not manual and (now.tm_hour - hour) % 24 < FULL_WINDOW_H


def warning_changes(results: list[Result], was: dict[str, list[str]],
                    partial: set[str]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """(new, gone) warnings per repo against those reported before. Gone only
    after a complete green run: a red, cut off or ``partial`` one (slow tests
    not run) may not have come to the place that warns."""
    new, gone = {}, {}
    for r in results:
        old = was.get(r.repo) or []
        if fresh := [w for w in r.warnings if w not in old]:
            new[r.repo] = fresh
        if r.ok and r.repo not in partial and (left := [w for w in old if w not in r.warnings]):
            gone[r.repo] = left
    return new, gone


WARNINGS_TEXT_CHARS = 1000      # the channel's message is limited; live.json has them all


def warnings_text(results: list[Result], new: dict[str, list[str]], gone: dict[str, list[str]]) -> str:
    """The message's own section, new ones first ("" = no warnings)."""
    rows = [(w not in new.get(r.repo, []), r.repo, w) for r in results for w in r.warnings]
    lines = [f"- {repo}: {w}" + ("" if known else " (neu)") for known, repo, w in sorted(rows, key=lambda x: x[0])]
    lines += [f"- {repo}: erledigt: {w}" for repo, texts in sorted(gone.items()) for w in texts]
    if not lines:
        return ""
    out, size = [], 0
    for ln in lines:
        size += len(ln) + 1
        if size > WARNINGS_TEXT_CHARS:
            out.append(f"… und {len(lines) - len(out)} weitere (alle in live.json)")
            break
        out.append(ln)
    return "⚠️ **Warnungen** (machen keine Suite rot):\n" + "\n".join(out)


def live_message(results: list[Result], before: dict, new: Optional[dict[str, list[str]]] = None,
                 gone: Optional[dict[str, list[str]]] = None) -> Optional[tuple[str, str, str]]:
    """(title, text, level) for the channel, or None (all green, as before).
    Red is reported every day until it is fixed; a repo that turned green
    again gets one "wieder grün" note. A run without a verdict is named as
    such, not as red tests. ``new`` / ``gone``: changed warnings
    (``warning_changes``); alone they make a message at level info, unchanged
    ones only stand in a message that is sent anyway."""
    new, gone = new or {}, gone or {}
    warned = warnings_text(results, new, gone)
    red = [r for r in results if not r.ok]
    was_red = {k for k, v in (before.get("repos") or {}).items() if not v.get("ok", True)}
    healed = sorted(r.repo for r in results if r.ok and r.repo in was_red)
    notes = []
    if healed and red:
        notes.append("Wieder grün: " + ", ".join(healed))
    unclean = [f"{r.repo} ({'Stand hat sich während des Laufs geändert' if r.moved else 'uncommittete Änderungen'})"
               for r in results if r.dirty or r.moved]
    if unclean:
        notes.append("Nicht genau der Commit-Stand gemessen: " + ", ".join(unclean))
    if red:
        tests = [r.repo for r in red if not abnormal(r)]
        lost = [r.repo for r in red if abnormal(r)]
        title = " · ".join(([f"Tests rot im Live-Stand: {', '.join(tests)}"] if tests else [])
                           + ([f"{'ohne' if tests else 'Tests im Live-Stand ohne'} Ergebnis: {', '.join(lost)}"]
                              if lost else []))
        # Before the details: those are long and the end of the message may be cut.
        text = "\n".join(notes + ([""] if notes else [])) + (warned + "\n\n" if warned else "") + report(results)
        if tests:
            text += ("\n\nDer Live-Stand ist rot — das muss vor jedem Task in diesen Repos "
                     "repariert werden (Tasks laufen weiter: was hier rot ist, zählt bei ihnen nicht als ihr Fehler).")
        return title, text, "important"
    if healed:
        return "Tests wieder grün: " + ", ".join(healed), "\n".join(
            [short(results)] + notes + (["", warned] if warned else [])), "info"
    if new or gone:
        repos = ", ".join(sorted(new or gone))
        title = f"Neue Test-Warnungen: {repos}" if new else f"Test-Warnungen erledigt: {repos}"
        return title, f"Alle gemessenen Suiten sind grün.\n\n{warned}", "info"
    return None
