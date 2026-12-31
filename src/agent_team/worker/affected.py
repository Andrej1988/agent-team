"""Which running services contain what a task changed (docs/TASKS-V2.md, "Kein Dienst bleibt zurück").

The goal of a release names services, and it was written before the work was
done: a correction went into one service while the one that does the job kept
the old code. So the worker works it out: the files the task brought into the
live checkout against the build folders and mounts of what runs.
The release stage is told before it starts and asked once about what it left;
what then is neither new nor explained becomes a finding (tasks/db.py).
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Iterable, Optional

from .docker_gc import Runner, Unreadable, _call, _inspect, _run
from .release_watch import LABEL, services

SHOWN = 60      # rows in the prompt
SETTINGS_RE = re.compile(r"(^|/)(\.git\w+|\.dockerignore|\.env[\w.-]*|(docker-)?compose[\w.-]*\.ya?ml)$")


def _time(raw: str) -> float:
    try:
        return datetime.fromisoformat(raw).timestamp()
    except (TypeError, ValueError):
        return 0.0


def rel(path: str, roots: Iterable[str]) -> Optional[str]:
    """``path`` below the project's folder, also when a mount leads there by a
    detour (/srv/x/<folder>/…); None = elsewhere."""
    for r in roots:
        before, sep, rest = f"{path.rstrip('/')}/".partition(f"{r.rstrip('/')}/")
        if r and sep and (not before or before.startswith("/")):
            return rest.strip("/")
    return None


def _built_from(key: tuple[str, str, str], run: Runner) -> dict[str, list[str]]:
    """service -> its build folders. Nothing is filled in: the output would hold
    the passwords of the ``.env`` file, and a missing variable would be an error."""
    project, folder, files = key
    out = _call(run, ["docker", "compose", "-p", project, "--project-directory", folder,
                      *(x for f in files.split(",") if f for x in ("-f", f)), "--profile", "*",
                      "config", "--no-interpolate", "--no-env-resolution", "--format", "json"])
    try:
        cfg = json.loads(out)["services"]
        builds = {name: s.get("build") or {} for name, s in cfg.items()}
        return {name: [p for p in (b.get("context"), *(b.get("additional_contexts") or {}).values()) if p]
                for name, b in builds.items() if b}
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise Unreadable(f"compose {project}: {type(e).__name__}") from e


def locked(name: str) -> bool:
    """Real money: only the user's tap opens it (``AT_LOCKED_SERVICES``, e.g.
    "demo-live-* (real money; not demo-live-data-*)")."""
    only, _, but = (os.environ.get("AT_LOCKED_SERVICES") or "").partition(" not ")
    hit = [any(fnmatchcase(name, p) for p in re.findall(r"[\w.-]*\*", part)) for part in (only, but)]
    return hit[0] and not hit[1]


def look(files: dict[str, str], roots: Iterable[str], images: Optional[dict] = None, run: Runner = _run) -> dict[str, dict]:
    """container name -> {why, old, locked} of every running service that
    contains one of ``files`` (path below the project's folder -> since when it
    is live). ``old`` = it still runs without it. ``images``: what the services
    ran on before the change came; a cached build is as old as its layers."""
    roots, images = [r for r in roots if r], images or {}
    running = {n: s for n, s in services(roots, run).items() if s["status"] in ("running", "restarting")}
    # A compose file says how services run, not what: which of them it changes is the goal's business.
    settings = {rel(f, roots) for s in running.values() for f in s["files"].split(",")}
    files = {f: t for f, t in files.items() if f not in settings and not SETTINGS_RE.search(f)}
    if not files:
        return {}
    built: dict[tuple, Optional[dict]] = {}
    for s in running.values():
        key = (s["project"], s["dir"], s["files"])
        if key not in built:
            try:
                built[key] = _built_from(key, run)
            except Unreadable:
                built[key] = None       # then the whole folder counts
    made = {i["Id"]: _time(i["Created"]) for i in _inspect(run, ["image"], sorted({s["image"] for s in running.values()}))} if running else {}
    out: dict[str, dict] = {}
    new: dict[str, set[str]] = {}
    for name, s in running.items():
        known = built[(s["project"], s["dir"], s["files"])]
        folders = [s["dir"]] if known is None else known.get(s["service"], [])
        why, old = "", False

        def since(places: Iterable[str]) -> float:
            """When the newest change in ``places`` went live; 0 = none."""
            below = [p for x in places if (p := rel(x, roots)) is not None]
            return max((_time(t) for f, t in files.items() if any(not p or f == p or f.startswith(p + "/") for p in below)), default=0.0)
        if t := since(s["binds"]):
            why, old = "a changed file is mounted into it", _time(s["started"]) < t
        if t := since(folders):
            why = "built from " + ", ".join(sorted({rel(f, roots) or "." for f in folders if since([f])}))
            old = old or (made.get(s["image"], 0.0) < t and images.get(name, s["image"]) == s["image"])
            if not old:
                new.setdefault(s["project"], set()).add(s["image"])
        if why:
            out[name] = {"why": why, "old": old, "locked": locked(name), "project": s["project"], "built": why.startswith("built")}
    for project in sorted({s["project"] for s in out.values() if s["built"]}):
        out.update(_own(project, max(_time(t) for t in files.values()), new.get(project, set()), run))
    return out


def _own(project: str, since: float, new: set[str], run: Runner) -> dict[str, dict]:
    """Containers that a service of the project starts itself: compose does not
    know them, and a new image reaches them only when they are started anew."""
    rows = [ln.split("|") for ln in _call(run, [
        "docker", "ps", "--no-trunc", "--filter", f"label={LABEL}project={project}",
        "--format", f'{{{{.Names}}}}|{{{{.Label "{LABEL}project.working_dir"}}}}']).splitlines()]
    names = sorted(r[0] for r in rows if len(r) == 2 and not r[1] and not r[0].startswith("task-"))
    if not names:
        return {}
    ran = [c["Image"] for c in _inspect(run, ["container"], names)]
    made = {i["Id"]: _time(i["Created"]) for i in _inspect(run, ["image"], sorted(set(ran)))}
    old = sum(i not in new and made.get(i, 0.0) < since for i in ran)
    key = names[0] if len(names) == 1 else (os.path.commonprefix(names).rstrip("0123456789") or f"{project}-") + "*"
    return {key: {"why": f"{len(names)} containers a service starts itself, {old} of them from an older image", "old": old > 0,
                  "locked": locked(names[0]), "project": project, "built": False}}


def along(names: Iterable[str], roots: Iterable[str], here: str, run: Runner = _run) -> dict:
    """What a new build of these containers brings with it: every commit that
    came into their build folders and mounts since the image they run on was
    made, whichever task it is from. ``commits``: {repo, id, subject};
    ``since``: their oldest image; ``unknown``: the ones that cannot be told.
    ``here``: the project's folder as this process sees it."""
    roots = [r for r in roots if r]
    running, commits, since, unknown = services(roots, run), {}, [], []
    for name in names:
        try:
            s = running[name]
            made = _time(_inspect(run, ["image"], [s["image"]])[0]["Created"])
            built = _built_from((s["project"], s["dir"], s["files"]), run).get(s["service"], [])
            places = {p for x in (*built, *s["binds"], *s["files"].split(",")) if x and (p := rel(x, roots)) is not None}
            for p in sorted(places):
                commits.update(_commits(Path(here) / p, made, run))
            since.append(made)
        except (Unreadable, LookupError):
            unknown.append(name)
    return {"commits": list(commits.values()), "unknown": unknown,
            "since": datetime.fromtimestamp(min(since), timezone.utc).isoformat(timespec="seconds") if since else ""}


def _commits(place: Path, made: float, run: Runner) -> dict[str, dict]:
    """The reflog knows what the live checkout held at that time."""
    folder, what = (place, ".") if place.is_dir() else (place.parent, place.name)
    if not folder.is_dir():
        return {}
    git = ["git", "-C", str(folder)]
    top = _call(run, [*git, "rev-parse", "--show-toplevel"]).strip()
    r = run([*git, "rev-parse", f"HEAD@{{{datetime.fromtimestamp(made, timezone.utc):%Y-%m-%d %H:%M:%S} +0000}}"])
    if r.returncode or "only goes back to" in (r.stderr or ""):
        raise Unreadable(f"reflog of {top}")
    rows = _call(run, [*git, "log", "--no-merges", "--format=%H%x09%s", f"{r.stdout.strip()}..HEAD", "--", what]).splitlines()
    return {sha: {"repo": Path(top).name, "id": sha[:12], "subject": subject[:200]} for sha, _, subject in (x.partition("\t") for x in rows)}


def left(seen: dict[str, dict], reasons: dict[str, str]) -> dict[str, dict]:
    """What a release leaves behind: ``old`` nobody explained, ``said`` with the
    reason it gave, ``locked`` the ones only the user opens."""
    out: dict = {"old": {}, "said": {}, "locked": []}
    for name, s in seen.items():
        if not s["old"]:
            continue
        said = next((r for k, r in reasons.items() if k == name or fnmatchcase(name, k)), "")
        if s["locked"]:
            out["locked"].append(name)
        elif said:
            out["said"][name] = said
        else:
            out["old"][name] = s["why"]
    return out


def rows(seen: dict[str, dict]) -> str:
    out = [f"- `{n}`: {s['why']}" + (" (locked, only the user opens it)" if s["locked"] else "") for n, s in sorted(seen.items())]
    return "\n".join(out[:SHOWN] + ([f"- … and {len(out) - SHOWN} more of the same kind"] if len(out) > SHOWN else []))
