"""Test suites the worker runs itself — code decides, not the agent.

team.yaml::

    test_suites:
      backend:                      # repo (sub-repo folder; "." = the project root repo)
        run: >-
          docker run --rm --name {name} --memory 4g -v {repo}:/app:ro -w /app
          backend:latest python -m pytest -q -p no:cacheprovider
        timeout_min: 15             # default 20
        timeout_full_min: 90        # optional: the command has a full mode (see below)
        selects_tests: true         # the command passes $AT_PYTEST_ARGS to pytest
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

Full mode: slow tests that the normal run leaves out. A suite with
``timeout_full_min`` gets ``AT_FULL=1`` in the nightly run (and only there:
tasks, "Übernehmen", a manual or a late catch-up run stay fast) with that time
limit, and ``AT_FULL_ADMIT_TIMEOUT`` (seconds one container may wait for the
shared memory budget). After the normal run the command prints
``… default run rc=<n> …`` and per slow file one line
``AT_FULL_RESULT <key> <file> <marker> rc=<n> dur=<s> … [error=<why>]``; its
exit code is red when either part is. No such line at all counts as red: a
full run that ran nothing must not look green. On a time limit the command
gets TERM and ``STOP_GRACE_FULL_S`` to remove its containers before KILL.

``{repo}`` is the repo's absolute host path (shell-quoted), ``{name}`` a
container name prefix the worker kills on a timeout (``{name}`` and
``{name}-…``), ``{team}`` the team folder
(e.g. ``bash {team}/run-suite.sh {repo} {name} backend:latest``). The whole suite, never a
subset: a test that is not run cannot fail.

Where they run:

- **start of a task** (first implement stage, repos the task names): the
  starting point must be green. Red → the stage asks the user whether the
  task repairs it too or stops.
- **end of the last implement stage** (repos the task changed): red turns the
  stage's verdict into ``fail`` (backend, ``tasks/db.complete_stage``), which
  sends the task back for a fix; the same repo red twice blocks it.
- **"Übernehmen"** (after the rebase onto the live branch, before the live
  checkout moves): exactly the code that lands must be green.
- **daily on the live checkout**: catches commits made outside tasks.
"""

from __future__ import annotations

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
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

log = logging.getLogger("agent-team")

DEFAULT_TIMEOUT_MIN = 20
TAIL_LINES = 40
MAX_FAILED = 30
_FAILED_RE = re.compile(r"^(FAILED|ERROR)\s+(\S+)")
_SUMMARY_RE = re.compile(r"\b\d+ (passed|failed|errors?|error)\b")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_PEAK_RE = re.compile(r"^AT_MEMORY_PEAK (\S+) (\d+)\s*$", re.M)
# Line coverage the run reported (``AT_COVERAGE=1``): "AT_COVERAGE <key> <subdir>
# <json>", json = {file relative to the subdir: [executed ranges, missing ranges]}.
_COV_RE = re.compile(r"^AT_COVERAGE (\S+) (\S+) (.*)$", re.M)

_FULL_RE = re.compile(r"^AT_FULL_RESULT (\S+) (\S+) (\S+) (.*)$", re.M)
_DEFAULT_RC_RE = re.compile(r"^.*\bdefault run rc=(-?\d+).*$", re.M)
_ERROR_RE = re.compile(r"^.*\| ERROR \| .*$", re.M)
FULL_ADMIT_TIMEOUT_S = 900
STOP_GRACE_S = 5
STOP_GRACE_FULL_S = 30
FULL_WINDOW_H = 3      # a nightly run starting later than this after its hour stays fast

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

    def to_dict(self) -> dict:
        return asdict(self)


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
        cmd = " ".join(str(spec["run"]).split())
        if team_dir is not None:
            cmd = cmd.replace("{team}", shlex.quote(str(team_dir)))
        out[str(repo)] = Suite(str(repo), cmd, int(minutes * 60), bool(spec.get("selects_tests")), full_s)
    return out


def container_name(scope: str, repo: str) -> str:
    """Names the docker proxy accepts for throwaway containers (``task-…``)."""
    slug = _SLUG_RE.sub("-", (repo if repo != "." else "root").lower()).strip("-") or "repo"
    return f"task-{scope}-suite-{slug}"[:120]


def command(suite: Suite, path: Path, name: str) -> str:
    return suite.run.replace("{repo}", shlex.quote(str(path))).replace("{name}", shlex.quote(name))


def git_head(path: Path) -> str:
    r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(path), capture_output=True, text=True, timeout=60)
    return r.stdout.strip() if r.returncode == 0 else ""


def parse(output: str) -> tuple[str, list[str]]:
    """(pytest's final line or the last output line, failed test ids)."""
    lines = [ln.rstrip() for ln in (output or "").splitlines() if ln.strip()]
    failed = []
    for ln in lines:
        m = _FAILED_RE.match(ln)
        if m and m.group(2) not in failed:
            failed.append(m.group(2))
    summary = next((ln.strip("= ").strip() for ln in reversed(lines) if _SUMMARY_RE.search(ln)), "")
    if not summary and lines:
        summary = lines[-1][:300]
    return summary, failed[:MAX_FAILED]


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


# One suite at a time per worker (tasks' gates and the daily run alike):
# parallel runs — several tasks checking their starting point at once, each
# with a big ML suite — filled the shared memory slice, the kernel killed test
# processes and healthy suites came back red (2026-11-27).
_RUN_LOCK = threading.Lock()


def abnormal(res: "Result") -> bool:
    """Ended without pytest's final line (killed, OOM, crashed runner) or
    not with a test verdict (exit 0 = green, 1 = tests failed)."""
    return not res.ok and (res.code not in (1,) or not _SUMMARY_RE.search(res.summary or ""))


def run(suite: Suite, path: Path, name: str, env: Optional[dict] = None,
        coverage: bool = False, full: bool = False) -> Result:
    """Run one suite (serialized per worker); never raises. A run that ended
    abnormally (``abnormal``) is repeated once, with the configured memory
    limit instead of the measured one and without coverage — only a test
    verdict counts. ``coverage``: ask the command for line coverage
    (``AT_COVERAGE=1``; a command that ignores it just reports none). ``full``:
    full mode, if the suite has one; the repeat then covers the normal run
    only, the slow files keep their first result."""
    with _RUN_LOCK:
        res = _run_once(suite, path, name, env, coverage=coverage, full=full and suite.timeout_full_s is not None)
        if abnormal(res) and res.code is not None:   # not after a timeout: that would double it
            log.warning("suite %s ended abnormally (exit %s, %r) — running it once more",
                        suite.repo, res.code, res.summary[:120])
            first = res
            res = _run_once(suite, path, name, env, adaptive=False)   # configured limit: maybe it was memory
            if abnormal(res):
                res.tail = (f"(zweiter Versuch; der erste endete ebenfalls ohne Ergebnis, Exit {first.code})\n"
                            + res.tail)
            if first.full is not None:
                res.full = first.full
                res.ok = res.ok and full_green(first.full)
                if not res.ok and res.code == 0:
                    res.code = 1
                    res.tail = first.tail
                res.failed = (res.failed + [f for f in first.failed if f not in res.failed])[:MAX_FAILED]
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


def _load_memory() -> dict:
    try:
        return json.loads(MEMORY_FILE.read_text(encoding="utf-8")) if MEMORY_FILE else {}
    except (OSError, ValueError):
        return {}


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
        peaks = [int(p) for p in (rec.get("peaks") or []) if int(p) > 0]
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
            rec["peaks"] = ([int(p) for p in rec.get("peaks") or []] + [peak])[-PEAKS_KEPT:]
            rec["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = MEMORY_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            tmp.replace(MEMORY_FILE)
        except OSError as e:
            log.warning("suite memory peaks not saved: %s", e)
    return found


def _execute(cmd: str, env: dict, timeout_s: float, name: str, grace_s: float) -> tuple[str, Optional[int]]:
    """(stdout + stderr, exit code; None = time limit). On the limit the whole
    process group gets TERM — a command may clean up its own containers —
    and KILL after ``grace_s``."""
    p = subprocess.Popen(["bash", "-c", cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         errors="replace", env=env, start_new_session=True)

    def stop(sig: int) -> None:
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            pass

    code: Optional[int] = None
    try:
        out, err = p.communicate(timeout=timeout_s)
        code = p.returncode
    except subprocess.TimeoutExpired:
        stop(signal.SIGTERM)
        try:
            out, err = p.communicate(timeout=grace_s)
        except subprocess.TimeoutExpired:
            stop(signal.SIGKILL)
            out, err = p.communicate()
        _kill(name)
    except BaseException:
        stop(signal.SIGKILL)
        p.wait()
        raise
    return (out or "") + (("\n" + err) if err else ""), code


def _run_once(suite: Suite, path: Path, name: str, env: Optional[dict] = None,
              adaptive: bool = True, coverage: bool = False, full: bool = False) -> Result:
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
    run_env = {**os.environ, **(env or {})}
    for k in ("AT_SUITE_MEMORY", "AT_COVERAGE", "AT_FULL"):
        run_env.pop(k, None)
    if coverage:
        run_env["AT_COVERAGE"] = "1"
    if full:
        run_env["AT_FULL"] = "1"
        run_env.setdefault("AT_FULL_ADMIT_TIMEOUT", str(FULL_ADMIT_TIMEOUT_S))
    plan = memory_plan() if adaptive else ""
    if plan:
        run_env["AT_SUITE_MEMORY"] = plan
    cov: dict = {}
    try:
        out, code = _execute(cmd, run_env, limit, name, STOP_GRACE_FULL_S if full else STOP_GRACE_S)
        if code is None:
            out += f"\nZeitüberschreitung nach {limit // 60} min — abgebrochen."
        else:
            record_peaks(out)
            cov = parse_coverage(out)
        out = _COV_RE.sub("", _PEAK_RE.sub("", out))
    except OSError as e:
        out, code = f"Suite nicht startbar: {e}", None
    summary, failed = parse(out)
    tail = "\n".join(out.strip().splitlines()[-TAIL_LINES:])
    ok = code == 0
    results: Optional[list[dict]] = None
    if full:
        results = parse_full(out)
        ok = ok and full_green(results)
        m = _DEFAULT_RC_RE.search(out)
        if m:            # the suite's verdict line is the normal run's, not the last slow file's
            summary = parse(out[:m.start()])[0]
            if code == 0 and not ok:
                code = 1
            elif code == 1 and int(m.group(1)) not in (0, 1):
                code = int(m.group(1))      # a crashed normal run stays recognisable
        elif code == 0 and not ok:
            code = 1
        if code is None:
            summary += f" — Zeitlimit {limit // 60} min erreicht"
        if not results:
            failed = ["Vollmodus: keine Datei gemeldet"] + failed
        failed = (_full_failures(results) + failed)[:MAX_FAILED]
        errors = [ln for ln in _ERROR_RE.findall(out) if ln not in tail]
        tail = "\n".join(errors[-10:] + [tail])
    res = Result(suite.repo, ok, code, round(time.monotonic() - t0, 1), summary, failed, tail, head, cov, results)
    log.info("suite %s (%s): %s in %.0fs — %s%s", suite.repo, path, "green" if res.ok else "RED",
             res.seconds, summary, f" · {full_text(results)}" if results is not None else "")
    return res


def run_many(suites: dict[str, Suite], paths: dict[str, Path], scope: str,
             env: Optional[dict] = None, coverage: bool = False, full: bool = False) -> list[Result]:
    """Run the suites of the given repos one after another (sorted; never two
    at once in this worker, see ``_RUN_LOCK``)."""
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


def short(results: list[Result]) -> str:
    """One line per repo for the chat."""
    return "\n".join(f"{'✅' if r.ok else '❌'} {r.repo}: {r.summary or ('grün' if r.ok else 'rot')}"
                     f" ({r.seconds:.0f} s)" + (f" · {full_text(r.full)}" if r.full is not None else "")
                     for r in results)


def report(results: list[Result], tail: bool = True) -> str:
    """Readable report; failing repos with their failed tests (and output tail)."""
    parts = [short(results)]
    for r in results:
        if r.ok:
            continue
        block = f"\n**{r.repo}** — Exit {r.code if r.code is not None else '–'}"
        if abnormal(r):
            block += (" — **ohne Testergebnis beendet** (abgebrochen, z. B. Speicher/Zeit) — "
                      "das ist kein Testfehler, sondern ein Problem der Ausführung")
        if r.failed:
            block += "\n" + "\n".join(f"- {t}" for t in r.failed)
        if tail and r.tail:
            block += "\n```\n" + r.tail[-2500:] + "\n```"
        parts.append(block)
    return "\n".join(parts)


def evidence(results: list[Result]) -> dict:
    """What the backend's stage gate reads (``tasks/db.complete_stage``)."""
    return {"ok": all_green(results),
            "repos": {r.repo: {"ok": r.ok, "summary": r.summary, "failed": r.failed, "head": r.head}
                      for r in results},
            "report": report(results)[:6000]}


# ---- daily run on the live checkout ----------------------------------------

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
    ``<control>/suites/live.run`` (manual trigger) is handled by the caller."""
    now = now or time.localtime()
    today = time.strftime("%Y-%m-%d", now)
    return state.get("day") != today and now.tm_hour >= hour


def live_full(hour: int, manual: bool, now: Optional[time.struct_time] = None) -> bool:
    """Full mode only at night: not for the button, and not when the run is
    caught up later (a restart by day) — it takes hours and holds the suites
    of every task back."""
    now = now or time.localtime()
    return not manual and (now.tm_hour - hour) % 24 < FULL_WINDOW_H


def live_message(results: list[Result], before: dict) -> Optional[tuple[str, str, str]]:
    """(title, text, level) for the channel, or None (all green, as before).
    Red is reported every day until it is fixed; a repo that turned green
    again gets one "wieder grün" note."""
    red = [r for r in results if not r.ok]
    was_red = {k for k, v in (before.get("repos") or {}).items() if not v.get("ok", True)}
    healed = sorted(r.repo for r in results if r.ok and r.repo in was_red)
    if red:
        title = "Tests rot im Live-Stand: " + ", ".join(r.repo for r in red)
        text = (report(results) + "\n\nDer Live-Stand ist rot — das muss vor jedem Task in diesen Repos "
                "repariert werden (Tasks prüfen ihren Ausgangsstand und fragen dann nach).")
        if healed:
            text += "\n\nWieder grün: " + ", ".join(healed)
        return title, text, "important"
    if healed:
        return "Tests wieder grün: " + ", ".join(healed), short(results), "info"
    return None
