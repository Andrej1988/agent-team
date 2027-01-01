"""Rollback for releases the lead autopilot started (docs/TASKS-V2.md).

Nobody watches such a release, so its agent's word is not enough. Before it the
worker notes which image every running service of the project uses; afterwards
it looks at the services itself and, unless the stage passed and everything
runs, puts the old images back with the compose labels of the containers.

Only images are put back. What changes more than that (compose files, database
schema, settings) is never released by the autopilot (tasks/autorelease.py).
The code stays merged in the live checkout; the message says so.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from ..tasks import stage_result
from .docker_gc import L_PROJECT, Runner, Unreadable, _call, _inspect, _run

LABEL = "com.docker.compose."
OWN = ""             # the project's id (worker.py): what is marked as another project's is none of our services
SETTLE_S = 60.0      # a service that falls over does so in the first minute
HEALTH_S = 240.0     # and one with a health check gets this long
STEP_S = 10.0
STARTING = "wird nicht gesund"
BY_DESIGN = 3        # a container that has started anew this often before the release,
PER_HOUR = 1.0       # and at least so often an hour, does so by itself


def _time(raw: str) -> float:
    try:
        return datetime.fromisoformat(raw).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _under(path: str, roots: Iterable[str]) -> bool:
    return any(r and (path == r.rstrip("/") or path.startswith(r.rstrip("/") + "/")) for r in roots)


def services(roots: Iterable[str], run: Runner = _run) -> dict[str, dict]:
    """container name -> how it runs, for the compose services started from
    the project's folder. Raises ``Unreadable``."""
    roots = [r for r in roots if r]
    rows = [f"{ln.strip()}||".split("|") for ln in _call(run, [
        "docker", "ps", "-a", "--no-trunc", "--filter", f"label={LABEL}service", "--format",
        f'{{{{.ID}}}}|{{{{.Label "{LABEL}project.working_dir"}}}}|{{{{.Label "{L_PROJECT}"}}}}']).splitlines()]
    mine = [i for i, folder, project, *_ in rows if _under(folder, roots) and project in ("", OWN)]
    out: dict[str, dict] = {}
    for c in _inspect(run, ["container"], mine) if mine else []:
        lb, st = c["Config"].get("Labels") or {}, c["State"]
        if lb.get(LABEL + "oneoff", "False").lower() == "true":
            continue
        out[c["Name"].lstrip("/")] = {
            "id": c["Id"], "image": c["Image"], "ref": c["Config"]["Image"], "status": st.get("Status"),
            "health": (st.get("Health") or {}).get("Status"), "restarts": int(c.get("RestartCount") or 0),
            "started": st.get("StartedAt"), "age": max(0.0, time.time() - made) if (made := _time(c.get("Created"))) else 0.0,
            # An init folder is read once, when the database is made.
            "binds": [m["Source"] for m in c.get("Mounts") or [] if m.get("Type") == "bind"
                      and not str(m.get("Destination")).startswith("/docker-entrypoint-initdb.d")],
            "project": lb.get(LABEL + "project"), "service": lb.get(LABEL + "service"),
            "dir": lb.get(LABEL + "project.working_dir"), "files": lb.get(LABEL + "project.config_files") or ""}
    return out


def _tag_ids(refs: Iterable[str], run: Runner) -> dict[str, str]:
    """What the tags point at now; one that is gone is left out."""
    out = {}
    for ref in sorted({r for r in refs if not r.startswith("sha256:") and "@" not in r}):
        try:
            out[ref] = _inspect(run, ["image"], [ref])[0]["Id"]
        except (Unreadable, IndexError, KeyError):
            continue
    return out


def self_started(run: Runner = _run) -> dict[str, list[str]]:
    """compose project -> the running containers that services of it started themselves.
    Such a service marks them as ``oneoff`` (or compose takes them for leftovers), and
    compose itself always adds the folder. Nothing else tells them apart: an image keeps
    the labels it was built with, so what anybody runs from it by hand has those as well."""
    row = "|".join(["{{.Names}}", *(f'{{{{.Label "{label}"}}}}' for label in (f"{LABEL}project", f"{LABEL}project.working_dir", L_PROJECT))])
    out: dict[str, list[str]] = {}
    for ln in _call(run, ["docker", "ps", "--filter", f"label={LABEL}oneoff=True", "--format", row]).splitlines():
        name, project, folder, owner, *_ = f"{ln.strip()}|||".split("|")
        if project and not folder and owner in ("", OWN) and not name.startswith("task-"):
            out.setdefault(project, []).append(name)
    return out


def begin(path: Path, roots: Iterable[str], run: Runner = _run) -> dict:
    """The state to go back to, kept in ``path`` over a restart or a wait of
    the stage. What somebody else rolled out while it waited is not ours to
    take back: that becomes the state to go back to."""
    now = services(roots, run)
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
        before, left = old["before"], old.get("left")
        if left is not None:
            for name, s in now.items():
                if left.get(name) != s["image"]:
                    before[name] = s
        snap = {"before": before, "tags": {**_tag_ids([s["ref"] for s in now.values()], run), **old["tags"]}, "left": None}
    except FileNotFoundError:
        if not now:
            raise Unreadable("keine laufenden Dienste des Projekts gefunden") from None
        snap = {"before": now, "tags": _tag_ids([s["ref"] for s in now.values()], run), "left": None}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Unreadable(f"Stand vor dem Rollout nicht lesbar: {e}") from e
    snap["own"] = {project: len(names) for project, names in self_started(run).items()}
    _save(path, snap)
    return snap


def _save(path: Path, snap: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap), encoding="utf-8")
    tmp.replace(path)


def _by_itself(b: dict) -> float:
    """Restarts a second of a container whose job ends and starts anew; 0 = it
    should run through, however often it fell over in its long life."""
    rate = b["restarts"] / b["age"] if b.get("age") else 0.0
    return rate if b["restarts"] >= BY_DESIGN and rate * 3600 >= PER_HOUR else 0.0


def problems(before: dict[str, dict], now: dict[str, dict]) -> dict[str, str]:
    """Services that ran before and do not run properly now. "starting" is one
    until its time is up (``settled``)."""
    out = {}
    for name, b in before.items():
        if b["status"] != "running":
            continue
        n, same = now.get(name), name in now and now[name]["id"] == b["id"]
        rate = _by_itself(b)
        most = float("inf") if rate and same else 1 + 2 * rate * n["age"] if rate and n else b["restarts"] if same else 0
        if n is None:
            out[name] = "fehlt"
        elif n["status"] != "running" and not (rate and n["status"] == "restarting"):
            out[name] = f"läuft nicht ({n['status']})"
        elif n["restarts"] > most:
            out[name] = "startet immer wieder neu"
        elif n["health"] in ("unhealthy", "starting") and b["health"] != n["health"]:
            out[name] = "meldet sich krank" if n["health"] == "unhealthy" else STARTING
    return out


def _patient(ask: Callable, sleep: Callable[[float], None]):
    """Docker (or its proxy) may be away for a moment."""
    for _ in range(2):
        try:
            return ask()
        except Unreadable:
            sleep(STEP_S)
    return ask()


def _too_few(own: dict[str, int], run: Runner, sleep: Callable[[float], None]) -> dict[str, str]:
    """Services that run less than half the containers again that they had started themselves."""
    if not any(n > 1 for n in own.values()):
        return {}
    now = {project: len(names) for project, names in _patient(lambda: self_started(run), sleep).items()}
    return {f"{project} (von selbst gestartet)": f"nur noch {now.get(project, 0)} von {n} Containern"
            for project, n in own.items() if n > 1 and now.get(project, 0) < n / 2}


def settled(before: dict[str, dict], roots: Iterable[str], run: Runner = _run, sleep: Callable[[float], None] = time.sleep,
            ours: Optional[set] = None) -> tuple[dict[str, dict], dict[str, str]]:
    """(services, problems) once every new container had time to fall over. A
    service outside ``ours`` gets the long wait: somebody may be replacing it."""
    waited = 0.0
    while True:
        now = _patient(lambda: services(roots, run), sleep)
        bad = problems(before, now)
        fresh = any(n in now and now[n]["id"] != b["id"] for n, b in before.items())
        booting = bool(bad) and all(why == STARTING or ours is not None and n not in ours for n, why in bad.items())
        if (waited >= SETTLE_S and not booting) or waited >= HEALTH_S or (not fresh and not bad):
            return now, bad
        sleep(STEP_S)
        waited += STEP_S


def changed(before: dict[str, dict], now: dict[str, dict]) -> list[str]:
    return sorted(n for n, b in before.items() if b["status"] == "running" and n in now and now[n]["image"] != b["image"])


def _put_back(name: str, b: dict, run: Runner) -> None:
    _call(run, ["docker", "tag", b["image"], b["ref"]])
    files = [x for f in b["files"].split(",") if f for x in ("-f", f)]
    _call(run, ["docker", "compose", "-p", b["project"], "--project-directory", b["dir"], *files,
                "up", "-d", "--no-deps", "--no-build", "--force-recreate", b["service"]])


def rollback(snap: dict, now: dict[str, dict], bad: dict[str, str], run: Runner = _run,
             ours: Optional[set] = None) -> tuple[list[str], list[str]]:
    """(put back, errors). A service whose image is the old one is left alone,
    unless it is gone and one of ``ours``: another one somebody took away."""
    before, done, errors = snap["before"], [], []
    todo = [*changed(before, now), *(n for n in bad if n in before and n not in now and (ours is None or n in ours))]
    for name in todo:
        try:
            _put_back(name, before[name], run)
            done.append(name)
        except Unreadable as e:
            errors.append(f"{name}: {e}")
    # Services may share a tag with different images behind it: at the end it
    # points where it did, so a later "up" brings nothing new.
    for ref in sorted({before[n]["ref"] for n in todo} & set(snap["tags"])):
        try:
            _call(run, ["docker", "tag", snap["tags"][ref], ref])
        except Unreadable as e:
            errors.append(f"{ref}: {e}")
    return done, errors


def finish(path: Path, roots: Iterable[str], outcome: str, run: Runner = _run,
           sleep: Callable[[float], None] = time.sleep, ours: Optional[Iterable[str]] = None) -> dict:
    """After the agent's turn. ``outcome``: its verdict, or "crashed". ``ours``:
    the services this release may have changed (None = unknown, then all); what
    somebody else rolled out meanwhile is neither judged nor put back. One that
    nobody rolled out but that fell over counts whoever owns it: this release may
    have done that.
    {ok, text, rolled_back}; ``ok`` False = the release counts as failed."""
    roots, ours = list(roots), None if ours is None else set(ours)
    try:
        snap = json.loads(path.read_text(encoding="utf-8"))
        before, own = snap["before"], snap.get("own") or {}
        now, bad = settled(before, roots, run, sleep, ours)
        theirs = [] if ours is None else [n for n in changed(before, now) if n not in ours]
        before = snap["before"] = {n: b for n, b in before.items() if n not in theirs}
        bad = {**{n: why for n, why in bad.items() if n not in theirs}, **_too_few(own, run, sleep)}
    except (OSError, ValueError, KeyError, Unreadable) as e:
        return {"ok": False, "rolled_back": [], "text": f"Ob alle Dienste laufen, ließ sich nicht prüfen: {e}. "
                                                        "Es wurde nichts zurückgesetzt."}
    said = "; ".join(f"{n} {why}" for n, why in sorted(bad.items()))
    if not bad and outcome in ("pass", "wait", "needs_input"):
        if outcome == "pass":
            path.unlink(missing_ok=True)
        else:
            _save(path, {**snap, "left": {n: s["image"] for n, s in now.items()}})
        return {"ok": True, "rolled_back": [], "text": "Alle Dienste laufen."}
    done, errors = rollback(snap, now, bad, run, ours)
    text = [f"Nach dem Rollout: {said}." if said else "Der Rollout ist nicht bestanden, die Dienste liefen aber."]
    if done:
        try:
            left = settled({n: {**b, "id": ""} if n in done else b for n, b in before.items()}, roots, run, sleep)[1] | _too_few(own, run, sleep)
        except Unreadable as e:
            left = {"Prüfung": str(e)}
        text.append(f"Zurück auf dem alten Stand: {', '.join(done)}.")
        text.append(stage_result.ALL_BACK if not left else
                    "ACHTUNG, danach noch nicht in Ordnung: " + "; ".join(f"{n} {w}" for n, w in sorted(left.items())) + ".")
        text.append("Der neue Code liegt weiter im Live-Ordner: Wer von dort neu baut, rollt ihn wieder aus.")
    elif not errors:
        text.append(stage_result.NOTHING_BACK)
    if theirs:
        text.append(f"Nicht zurückgesetzt, weil nicht Teil dieses Rollouts: {', '.join(theirs)}.")
    if errors:
        text.append("ACHTUNG, Zurücksetzen gescheitert: " + "; ".join(errors)[:600] + ".")
    path.unlink(missing_ok=True)
    return {"ok": False, "rolled_back": done, "text": " ".join(text)}
