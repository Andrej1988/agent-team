"""The daily run of all test suites on the live checkout (``test_suites_live``).

Two phases. Phase 1 runs every repo's normal suite through the same queue as
the tasks, behind them. Phase 2 runs the slow files of the suites with
``timeout_full_min`` (``AT_FULL_ONLY=1``), one repo after another but outside
the queue: it takes hours, and each container waits for its own share of the
memory budget, so tasks go on testing meanwhile. Phase 2 starts at most
``suites.FULL_WINDOW_H`` hours after the run's hour; it may run past that.

State in ``<control>/suites/live.json``, written after every repo:

- ``repos``: repo -> its last result, with its own ``at``. ``ok`` covers both
  phases, ``default_ok`` phase 1 alone. ``dirty`` / ``moved``: not exactly the
  commit in ``head`` was measured (never a starting point for a task).
- ``day``: the day the last nightly run *started*, set when it is over.
- ``run``: a nightly run that is not over: after a restart the repos that are
  done on the same commit are kept, the others follow. At most
  ``MAX_ATTEMPTS`` starts per day, then one alarm.
- ``red``: repos last reported red (for the "wieder grün" note);
  ``red_slow``: those whose slow files were red — a run without them does not
  make the repo green again.
- ``warned``: repo -> warnings (``AT_WARN`` lines) last reported; the same text
  is no reason for another message. ``repos.<repo>.warnings``: the last run's.
- ``notice`` / ``notified``: the message, its title starts with the kind of run
  (``suites.RUN_…``); sent again on later ticks until the
  web app took it.

A manual run (``<control>/suites/live.run``) is phase 1 only and leaves the
nightly run alone. Free of SDK imports.
"""

from __future__ import annotations

import logging
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from . import suites

log = logging.getLogger("tasks-worker")

MAX_ATTEMPTS = 2
RESUME_S = 12 * 3600        # an interrupted run older than this is not continued
RETRY_S = 300               # after an error, before the next start
NOTICE_RETRY_S = 60
WARNED_KEPT = 200           # warnings remembered per repo
NOT_STORED = ("tail", "coverage", "queued")


def uncommitted(path: Path) -> bool:
    """The checkout differs from its commit (untracked files count, ignored
    ones do not). Unknown counts as changed: no other gate may build on it.
    Takes no lock: people and agents work there."""
    try:
        r = subprocess.run(["git", "--no-optional-locks", "status", "--porcelain"], cwd=str(path),
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return True
    return r.returncode != 0 or bool(r.stdout.strip())


class LiveRun:
    """``tick()`` returns the next job (to run in a thread) or None."""

    def __init__(self, control: Path, root: Callable[[], Path], load: Callable[[], dict[str, suites.Suite]],
                 hour: int, channel: str, notify: Callable[[str, str, str], None],
                 stop: Callable[[], bool] = lambda: False, is_test: Optional[Callable[[str], bool]] = None):
        self.control, self.root, self.load = control, root, load
        self.hour, self.channel, self.notify = hour, channel, notify
        self.stop, self.is_test = stop, is_test
        self.running = False
        self._unsaved: Optional[dict] = None      # the state when the disk would not take it
        self._tries: dict[str, int] = {}          # starts per day, also when not saved
        self._pause_until = 0.0
        self._notice_after = 0.0

    # ---- state ----

    def state(self) -> dict:
        st = self._unsaved if self._unsaved is not None else suites.load_live_state(self.control)
        st = st if isinstance(st, dict) else {}
        if not isinstance(st.get("repos"), dict):
            st["repos"] = {}
        if not isinstance(st.get("warned"), dict):
            st["warned"] = {}
        if "red" not in st:
            st["red"] = sorted(k for k, v in st["repos"].items() if not v.get("ok", True))
        if "red_slow" not in st:
            st["red_slow"] = sorted(k for k, v in st["repos"].items()
                                    if v.get("full") and not suites.full_green(v["full"]))
        return st

    def save(self, st: dict) -> None:
        try:
            suites.save_live_state(self.control, st)
            self._unsaved = None
        except OSError as e:
            if self._unsaved is None:
                log.warning("live test state not saved (kept in memory): %s", e)
            self._unsaved = st

    # ---- what is due ----

    def tick(self, now: Optional[float] = None) -> Optional[Callable[[], None]]:
        if self.running or time.monotonic() < self._pause_until:
            return None
        try:
            job = self._due(time.time() if now is None else now)
        except Exception:  # noqa: BLE001 — never the poll loop's problem
            log.exception("live test suites: tick failed")
            self._pause_until = time.monotonic() + RETRY_S
            return None
        if job is None:
            return None
        self.running = True

        def guarded() -> None:
            try:
                job()
            except Exception:  # noqa: BLE001
                log.exception("live test suites failed")
                self._pause_until = time.monotonic() + RETRY_S
            finally:
                self.running = False
        return guarded

    def _due(self, now: float) -> Optional[Callable[[], None]]:
        cfg = self.load()
        st = self.state()
        if st.get("notified") is False and st.get("notice") and time.monotonic() >= self._notice_after:
            return lambda: self._send(st)
        if not cfg:
            return None
        local = time.localtime(now)
        today = time.strftime("%Y-%m-%d", local)
        trigger = self.control / "suites" / "live.run"
        due = suites.live_due(st, self.hour, local)
        run = st.get("run") if isinstance(st.get("run"), dict) else None
        if run and (now - float(run.get("started") or 0) > RESUME_S or (due and run.get("day") != today)):
            if due:
                log.warning("live test suites: the run of %s was never finished", run.get("day"))
            run = None
        if run or due:
            day = str(run["day"]) if run else today
            if max(int((run or {}).get("attempt") or 0), self._tries.get(day, 0)) >= MAX_ATTEMPTS:
                return lambda: self._give_up(st, run or {"day": day}, sorted(cfg))
            if run is None:
                run = {"day": day, "started": now, "full": suites.live_full(self.hour, False, local),
                       "attempt": 0, "repos": {}}
            if not run["full"]:
                trigger.unlink(missing_ok=True)       # the same run as the button's
            return lambda: self._nightly(st, run)
        if trigger.exists():
            trigger.unlink(missing_ok=True)
            return lambda: self._manual(st, trigger)
        return None

    # ---- runs ----

    def _nightly(self, st: dict, run: dict) -> None:
        day = run["day"]
        run["attempt"] = self._tries[day] = max(int(run.get("attempt") or 0), self._tries.get(day, 0)) + 1
        st["run"] = run
        self.save(st)
        log.info("live test suites (%s, attempt %d%s)", day, run["attempt"], ", with slow tests" if run["full"] else "")
        results = self._phases(st, run)
        if results is None:                 # a deploy waits: continue after the restart
            run["attempt"] = self._tries[day] = run["attempt"] - 1
            self.save(st)
            return
        st["day"] = day
        st.pop("run", None)
        self._finish(st, results, run.get("skipped") or [], suites.RUN_NIGHT if run["full"] else suites.RUN_LATE)

    def _manual(self, st: dict, trigger: Path) -> None:
        log.info("live test suites (manual run)")
        results = self._phases(st, {"day": time.strftime("%Y-%m-%d"), "full": False, "repos": {}})
        if results is None:
            trigger.touch()
            return
        st["manual_at"] = _now_iso()
        self._finish(st, results, [], suites.RUN_MANUAL)

    def _path(self, repo: str) -> Path:
        root = self.root()
        return root if repo == "." else root / repo

    def _phases(self, st: dict, run: dict) -> Optional[list[suites.Result]]:
        """All results, or None when stopped in between (``stop``)."""
        done: dict = run["repos"]
        results: dict[str, suites.Result] = {}
        names = sorted(self.load())
        with suites.caller("live", priority=suites.PRIO_LIVE):
            for repo in names:
                if self.stop():
                    return None
                path, old = self._path(repo), done.get(repo)
                if old and repo in st["repos"] and path.is_dir() and old.get("head") == suites.git_head(path):
                    results[repo] = suites.Result.from_dict({**st["repos"][repo], "repo": repo})
                    continue
                suite = self.load().get(repo)
                if suite is None:
                    continue
                if path.is_dir():
                    res = self._one(suite, path, coverage=True)
                else:
                    res = suites.Result(repo, False, None, 0.0, "Ordner fehlt im Live-Stand", kind="infra")
                results[repo] = res
                self._store(st, res, {"default_ok": res.ok})
                done[repo] = {"head": res.head}
                self.save(st)
                self._coverage(res, run["day"])
            if run["full"]:
                todo = [r for r in results if not done.get(r, {}).get("full") and self._path(r).is_dir()
                        and (s := self.load().get(r)) is not None and s.timeout_full_s is not None]
                if todo and not suites.live_full(self.hour, False):
                    log.warning("live test suites: too late for the slow tests of %s", ", ".join(todo))
                    run["skipped"] = todo
                    todo = []
                for repo in todo:
                    if self.stop():
                        return None
                    suite = self.load().get(repo)
                    if suite is None or suite.timeout_full_s is None:
                        continue
                    slow = self._one(suite, self._path(repo), full_only=True)
                    results[repo] = suites.merge_full(results[repo], slow)
                    self._store(st, results[repo], {"default_ok": st["repos"].get(repo, {}).get("default_ok")})
                    done.setdefault(repo, {})["full"] = True
                    self.save(st)
        return [results[r] for r in names if r in results]

    def _one(self, suite: suites.Suite, path: Path, **mode) -> suites.Result:
        head, dirty = suites.git_head(path), uncommitted(path)
        res = suites.run(suite, path, suites.container_name("live", suite.repo), **mode)
        res.moved = suites.git_head(path) != head
        res.dirty = dirty or uncommitted(path)
        res.head = head
        return res

    def _store(self, st: dict, res: suites.Result, extra: dict) -> None:
        rec = {k: v for k, v in res.to_dict().items() if k not in NOT_STORED}
        st["repos"][res.repo] = {**rec, **extra, "at": _now_iso()}

    def _coverage(self, res: suites.Result, day: str) -> None:
        if not res.coverage:
            return
        try:
            suites.save_coverage(self.control, [res], self.is_test, day=day)
        except Exception:  # noqa: BLE001 — a statistic, the run's result counts without it
            log.exception("coverage of %s not saved", res.repo)

    # ---- the message ----

    def _compare(self, st: dict, results: list[suites.Result]) -> Optional[tuple[str, str, str]]:
        """The message against what was reported before; updates ``red`` and ``warned``."""
        cfg = self.load()
        unknown = {r.repo for r in results if r.full is None and r.repo in st["red_slow"]
                   and r.repo in cfg and cfg[r.repo].timeout_full_s is not None}
        partial = {r.repo for r in results if r.full is None and r.repo in cfg
                   and cfg[r.repo].timeout_full_s is not None}
        new, gone = suites.warning_changes(results, st["warned"], partial)
        for repo in {*new, *gone}:
            st["warned"][repo] = [w for w in st["warned"].get(repo) or [] if w not in gone.get(repo, [])] \
                + new.get(repo, [])
            st["warned"][repo] = st["warned"][repo][-WARNED_KEPT:]
        st["warned"] = {k: v for k, v in st["warned"].items() if v}
        msg = suites.live_message(results, {"repos": {r: {"ok": False} for r in st["red"] if r not in unknown}},
                                  new, gone)
        names = {r.repo for r in results}
        st["red"] = sorted((set(st["red"]) - names) | {r.repo for r in results if not r.ok} | unknown)
        st["red_slow"] = sorted((set(st["red_slow"]) - names) | unknown | {
            r.repo for r in results if r.full is not None and not suites.full_green(r.full)})
        return msg

    def _finish(self, st: dict, results: list[suites.Result], skipped: list[str], which: str) -> None:
        msg = self._compare(st, results)
        if skipped:
            note = ("Langsame Tests heute nicht gelaufen, der Nachtlauf war nicht rechtzeitig so weit: "
                    + ", ".join(skipped))
            msg = (msg[0], f"{note}\n\n{msg[1]}", msg[2]) if msg else ("Langsame Tests nicht gelaufen", note, "info")
        names = {r.repo for r in results}
        st["repos"] = {k: v for k, v in st["repos"].items() if k in names}
        st["red"] = [r for r in st["red"] if r in names]
        st["warned"] = {k: v for k, v in st["warned"].items() if k in names}
        st["red_slow"] = [r for r in st["red_slow"] if r in names]
        st["at"] = _now_iso()
        self._announce(st, (f"{which} · {msg[0]}", *msg[1:]) if msg else None)

    def _give_up(self, st: dict, run: dict, names: list[str]) -> None:
        done = [r for r in names if r in (run.get("repos") or {}) and r in st["repos"]]
        results = [suites.Result.from_dict({**st["repos"][r], "repo": r}) for r in done]
        missing = [r for r in names if r not in done]
        text = (f"Der Testlauf vom {run['day']} wurde {MAX_ATTEMPTS}-mal begonnen und nie fertig "
                "(Neustart oder Fehler, siehe Worker-Log). Der nächste Versuch ist der nächste Nachtlauf.")
        if missing:
            text += "\nNicht gemessen: " + ", ".join(missing)
        part = self._compare(st, results)
        if part:
            text += f"\n\n**{part[0]}**\n{part[1]}"
        st["day"] = run["day"]
        st.pop("run", None)
        log.error("live test suites: giving up on the run of %s after %d attempts", run["day"], MAX_ATTEMPTS)
        self._announce(st, (f"{suites.RUN_NIGHT} · abgebrochen", text, "important"))

    def _announce(self, st: dict, msg: Optional[tuple[str, str, str]]) -> None:
        if msg:
            st["notice"] = {"title": msg[0], "text": msg[1], "level": msg[2]}
            st["notified"] = False
        self.save(st)
        if msg:
            self._send(st)

    def _send(self, st: dict) -> None:
        n = st["notice"]
        if self.channel:
            try:
                self.notify(n["title"], n["text"], n["level"])
            except Exception as e:  # noqa: BLE001 — web app restarting: later ticks try again
                log.warning("live test message not sent, will retry: %s", e)
                self._notice_after = time.monotonic() + NOTICE_RETRY_S
                return
        else:
            log.warning("live test suites: test_suites_live.channel is not set, not sent: %s", n["title"])
        st.pop("notice", None)
        st["notified"] = True
        self.save(st)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
