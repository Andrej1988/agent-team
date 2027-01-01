"""Remove what finished tasks leave behind in Docker, and nothing else.

Stages start test containers, networks and images; rebuilds leave the old
image of a service behind (untagged, "dangling"). Nobody removed them, and the
host disk filled up. This module removes them, with protections that are
deliberately stricter than convenient:

Marking. A stage's environment carries ``AT_DOCKER_LABELS``
(``label_env``); the ``docker`` wrapper in the worker image
(``tools/docker-labels``) adds them as ``--label`` to ``run``/``create``/
``build``/``volume create``/``network create``, on an image under names of
their own (``BUILT``). Objects are attributed by label, never by name alone:
task numbers overlap between projects. What a container may only have from its
image does not count (``_its_own``).

Removed (``task_plan``), once the task is ``done``/``closed``:
* stopped containers with ``at.project``/``at.task`` of the task
  (``docker rm -v``: their anonymous volumes go with them),
* the task's networks no container uses,
* the task's own test images, unused: built by a stage (not a confirm role),
  untagged or named ``task-…``. Any other name was given on purpose (an
  experiment, a deploy) and is only reported.

Old images (``image_plan``, daily): untagged images of the project and its
rollback states, once no container has used them for ``keep_days``. A rollback
state is recognised by its tags (``pre-…``, ``vor-…``, ``rollback-…``,
``before-…``; a ``task-<id>`` tag beside them is fine), not by the register:
that one lists every image running before a deploy, experiments included, and
only protects. "Last used" comes from the collector (``collect``, at least
hourly), never from the build date: bots run for days on old images. An image
the collector never saw counts as unknown until it has watched without a gap
for ``keep_days``, and stays while its build is younger than that. An image belongs to the project when it has its
``at.project`` label, is in its register, the collector saw it in one of its
containers, or it shares its repository name with such an image.

Never: open tasks (also the task a rollback tag names) or tasks whose worktree
still holds commits or changes; ``:latest``; anything a container (any state)
uses; named volumes and unattributed objects (only reported); images in the
register or named in a repo's ``docs/tasks/*/deploy*.md`` / ``rollout*.md``
within the window. When the inventory, the task status, the register or the
usage log cannot be read, nothing is removed. No ``prune`` of any kind.

Two switches (team.yaml ``docker_gc`` or env), each ``on`` / ``dry-run`` (logs
what it would remove) / ``off``: ``mode`` (``AT_DOCKER_GC``, default ``on``)
for everything, ``images`` (``AT_DOCKER_GC_IMAGES``, default ``dry-run``) for
the old images; ``images`` never goes further than ``mode``. Every action goes
to ``<control>/docker-gc/gc.log`` as ``ts | LEVEL | msg``; the chat only hears
about a full disk.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

log = logging.getLogger(__name__)

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]

LABELS_ENV = "AT_DOCKER_LABELS"
L_PROJECT, L_TASK, L_STAGE, L_CHAT = "at.project", "at.task", "at.stage", "at.chat"
L_SCOUT = "at.scout"
# An image hands its labels down to whatever runs from it, whoever starts that.
# So it says under these names who built it: ``at.image.task`` for ``at.task``.
BUILT = "at.image."
# Compose sets this on containers only, as does a service on those it starts
# itself; compose's project and service are on the images it built too, and a
# plain ``docker run`` inherits them.
L_COMPOSE = "com.docker.compose.oneoff"
# Test databases a stage starts beside its tests and forgets. Only these go
# while they still run: any other running container may be work in progress.
THROWAWAY_IMAGES = {"postgres", "redis", "valkey", "mysql", "mariadb"}
MODES = ("off", "dry-run", "on")
DAY = 86400.0
GAP_S = 6 * 3600          # collector silent longer than this: coverage starts over
RECENT_S = 48 * 3600      # files written this recently are only reported, never touched
STOPPED = {"exited", "created", "dead"}
_HEX = re.compile(r"\b(?:sha256:)?([0-9a-f]{12,64})\b")
_ROLLBACK_TAG = re.compile(r"^(?:pre|vor|rollback|before)[-_]")
_TASK_TAG = re.compile(r"^task-\d+$")
_TAG_TASK = re.compile(r"task-?(\d+)")
_DOC_GLOBS = ("docs/tasks/*/deploy*.md", "docs/tasks/*/rollout*.md")


class Unreadable(Exception):
    """Status, inventory, register or usage log could not be read: remove nothing."""


# ---- config -----------------------------------------------------------------

@dataclass
class Config:
    mode: str = "on"
    images: str = "dry-run"
    keep_days: float = 7.0
    hour: int = 4
    disk_warn_pct: float = 80.0
    channel: str = ""

    @property
    def keep_s(self) -> float:
        return self.keep_days * DAY


def config(team: dict, fallback_channel: str = "") -> Config:
    cfg = team.get("docker_gc") if isinstance(team.get("docker_gc"), dict) else {}

    def switch(key: str, env: str, default: str) -> str:
        val = cfg.get(key)
        if isinstance(val, bool):           # YAML reads a bare on/off as a boolean
            val = "on" if val else "off"
        val = str(val or os.environ.get(env) or default).strip().lower()
        if val not in MODES:
            log.warning("docker_gc.%s %r unknown, using dry-run", key, val)
            return "dry-run"
        return val

    mode = switch("mode", "AT_DOCKER_GC", "on")
    images = min(switch("images", "AT_DOCKER_GC_IMAGES", "dry-run"), mode, key=MODES.index)

    def num(key: str, default: float, lo: float, hi: float) -> float:
        try:
            return min(max(float(cfg.get(key, default)), lo), hi)
        except (TypeError, ValueError):
            return default

    return Config(mode=mode, images=images, keep_days=num("keep_days", 7, 1, 365), hour=int(num("hour", 4, 0, 23)),
                  disk_warn_pct=num("disk_warn_pct", 80, 1, 100),
                  channel=str(cfg.get("channel") or fallback_channel or "").strip())


def _clean(s) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", str(s))[:80]


def label_env(project: str, tid: int, stage: str) -> dict:
    """Stage env: the docker wrapper turns this into ``--label`` flags."""
    return {LABELS_ENV: f"{L_PROJECT}={_clean(project)},{L_TASK}={int(tid)},{L_STAGE}={_clean(stage)}"}


def scout_label_env(project: str, scout: str) -> dict:
    """Scout env: what a scout starts is a throwaway (``scout_plan``)."""
    return {LABELS_ENV: (f"{L_PROJECT}={_clean(project)}," if project else "") + f"{L_SCOUT}={_clean(scout)}"}


def chat_label_env(project: str, channel: str, task_id: Optional[int]) -> dict:
    """Chat env: containers a chat session starts carry ``at.chat`` (and ``at.task`` for task chats)."""
    spec = f"{L_PROJECT}={_clean(project)},{L_CHAT}={_clean(channel)}"
    if task_id is not None:
        spec += f",{L_TASK}={int(task_id)}"
    return {LABELS_ENV: spec}


# ---- log --------------------------------------------------------------------

class GcLog:
    """``ts | LEVEL | msg`` lines in ``<dir>/gc.log`` (and the worker log)."""

    def __init__(self, path: Optional[Path]):
        self.path = path

    def __call__(self, level: str, msg: str) -> None:
        getattr(log, "warning" if level in ("WARN", "ERROR") else "info")("docker-gc: %s", msg)
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} | {level} | {msg}\n")
        except OSError as e:
            log.warning("docker-gc log %s: %s", self.path, e)


# ---- docker inventory -------------------------------------------------------

def _run(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=180)


def _call(run: Runner, cmd: list[str]) -> str:
    try:
        r = run(cmd)
    except (OSError, subprocess.SubprocessError) as e:
        raise Unreadable(f"{' '.join(cmd[:3])}: {e}") from e
    if r.returncode != 0:
        raise Unreadable(f"{' '.join(cmd[:3])}: {(r.stderr or '').strip()[:300]}")
    return r.stdout or ""


def _inspect(run: Runner, kind: list[str], ids: list[str]) -> list[dict]:
    out: list[dict] = []
    for i in range(0, len(ids), 100):
        raw = _call(run, ["docker", *kind, "inspect", *ids[i:i + 100]])
        try:
            out += json.loads(raw or "[]")
        except ValueError as e:
            raise Unreadable(f"docker {' '.join(kind)} inspect: {e}") from e
    return out


@dataclass
class Container:
    id: str
    name: str
    state: str
    image: str
    labels: dict
    volumes: list[str]     # names of mounted volumes
    anon_volumes: list[str]
    networks: list[str]    # network names
    created: Optional[float] = None


_ISO_RE = re.compile(r"^(\d{4}-\d\d-\d\d)T(\d\d:\d\d:\d\d)(?:\.\d+)?")   # docker network inspect


def _created(raw: str) -> Optional[float]:
    """``2026-12-25 20:47:24 +0000 UTC`` (docker ps) -> epoch"""
    try:
        return datetime.strptime(" ".join(raw.split()[:3]), "%Y-%m-%d %H:%M:%S %z").timestamp()
    except ValueError:
        return None


@dataclass
class Image:
    id: str
    tags: list[str]
    size: int
    labels: dict
    created: Optional[float] = None


@dataclass
class Volume:
    name: str
    labels: dict


@dataclass
class Network:
    id: str
    name: str
    labels: dict
    attached: int          # endpoints of running containers
    created: Optional[float] = None


@dataclass
class Inventory:
    containers: list[Container] = field(default_factory=list)
    images: list[Image] = field(default_factory=list)
    volumes: list[Volume] = field(default_factory=list)
    networks: list[Network] = field(default_factory=list)


def _anonymous(v: dict) -> bool:
    name = str(v.get("Name") or "")
    return "com.docker.volume.anonymous" in (v.get("Labels") or {}) or bool(re.fullmatch(r"[0-9a-f]{64}", name))


def _labels(raw: str) -> dict:
    """``docker ps`` label string ``k=v,k=v`` (a value may contain commas). An
    empty one says nothing: a committed image has those of ours it lacks."""
    out: dict = {}
    last = None
    for part in (raw or "").split(","):
        k, sep, v = part.partition("=")
        if sep and k and not k.startswith(" "):
            out[k], last = v, k
        elif last is not None:
            out[last] += "," + part
    return {k: v for k, v in out.items() if v}


def image_refs(run: Runner) -> dict[str, str]:
    """``repo:tag`` and full id -> image id (to resolve ``docker ps``'s Image)."""
    out: dict[str, str] = {}
    for ln in _call(run, ["docker", "images", "--no-trunc", "--format", "{{.ID}} {{.Repository}}:{{.Tag}}"]).splitlines():
        iid, _, ref = ln.strip().partition(" ")
        if iid:
            out[iid] = iid
            if ref and "<none>" not in ref:
                out[ref] = iid
    return out


def _resolve(ref: str, refs: dict[str, str]) -> str:
    """``docker ps`` shows the tag while it still points at the container's
    image, else the image id itself."""
    raw, ref = ref, ref.split("@", 1)[0] or ref        # repo:tag@sha256:<digest>: the digest is not the id
    if ref in refs:
        return refs[ref]
    if not ref.startswith("sha256:") and ":" not in ref.rsplit("/", 1)[-1] and f"{ref}:latest" in refs:
        return refs[f"{ref}:latest"]
    if re.fullmatch(r"(sha256:)?[0-9a-f]{12,64}", ref):
        bare = ref.replace("sha256:", "")
        hit = [i for i in refs.values() if i.replace("sha256:", "").startswith(bare)]
        if len(set(hit)) == 1:
            return hit[0]
    return raw


def containers(run: Runner, refs: Optional[dict[str, str]] = None) -> list[Container]:
    """All containers from ``docker ps`` (the proxy lets a project list, but
    not inspect, other projects' containers)."""
    refs = image_refs(run) if refs is None else refs
    out = []
    for ln in _call(run, ["docker", "ps", "-a", "--no-trunc", "--format", "{{json .}}"]).splitlines():
        if not ln.strip():
            continue
        try:
            c = json.loads(ln)
        except ValueError as e:
            raise Unreadable(f"docker ps: {e}") from e
        mounts = [m for m in str(c.get("Mounts") or "").split(",") if m and not m.startswith("/")]
        out.append(Container(
            id=str(c.get("ID") or ""), name=str(c.get("Names") or "").split(",")[0],
            state=str(c.get("State") or "").lower(), image=_resolve(str(c.get("Image") or ""), refs),
            labels=_labels(str(c.get("Labels") or "")), volumes=mounts,
            anon_volumes=[m for m in mounts if re.fullmatch(r"[0-9a-f]{64}", m)],
            networks=[n for n in str(c.get("Networks") or "").split(",") if n],
            created=_created(str(c.get("CreatedAt") or ""))))
    return out


def _labels_of_unlisted(run: Runner, image: str) -> Optional[dict]:
    """``docker images`` leaves out what has no tag (since Docker 29), and a
    reference by digest is not among its names. None: the image is gone."""
    try:
        return (_inspect(run, ["image"], [image])[0].get("Config") or {}).get("Labels") or {}
    except (Unreadable, IndexError):
        return None


def _its_own(c: Container, of_image: Optional[dict]) -> dict:
    """The container's labels without those it may only have from its image: the
    same one there (an older image, or one built on it), or nobody knows what
    the image says. A name like ``task-12-…`` still says whose it is."""
    named = re.match(r"task-(\d+)", c.name)
    if named and named[1] == c.labels.get(L_TASK):
        return c.labels
    return {k: v for k, v in c.labels.items() if k not in (L_TASK, L_STAGE, L_CHAT, L_SCOUT)
            or (of_image is not None and of_image.get(k) != v)}


def inventory(run: Runner = _run) -> Inventory:
    refs = image_refs(run)
    inv = Inventory(containers=containers(run, refs))
    img_ids = sorted(set(refs.values()))
    on_image: dict[str, Optional[dict]] = {}
    for i in _inspect(run, ["image"], img_ids) if img_ids else []:
        tags = [t for t in i.get("RepoTags") or [] if t and t != "<none>:<none>"]
        labels = (i.get("Config") or {}).get("Labels") or {}
        on_image[i.get("Id", "")] = labels
        builder = {"at." + k.removeprefix(BUILT): v for k, v in labels.items() if k.startswith(BUILT)}
        inv.images.append(Image(i.get("Id", ""), tags, int(i.get("Size") or 0), {**labels, **builder},
                                _created(_ISO_RE.sub(r"\1 \2 ", str(i.get("Created") or "")))))
    for c in inv.containers:
        if c.image not in on_image:
            on_image[c.image] = _labels_of_unlisted(run, c.image)
        c.labels = _its_own(c, on_image.get(c.image))
    vols = _call(run, ["docker", "volume", "ls", "-q"]).split()
    for v in _inspect(run, ["volume"], vols) if vols else []:
        labels = dict(v.get("Labels") or {})
        if _anonymous(v):
            labels.setdefault("com.docker.volume.anonymous", "")
        inv.volumes.append(Volume(str(v.get("Name") or ""), labels))
    nets = _call(run, ["docker", "network", "ls", "-q", "--no-trunc"]).split()
    for n in _inspect(run, ["network"], nets) if nets else []:
        inv.networks.append(Network(n.get("Id", ""), str(n.get("Name") or ""), n.get("Labels") or {},
                                    len(n.get("Containers") or {}), _created(_ISO_RE.sub(r"\1 \2 ", str(n.get("Created") or "")))))
    return inv


# ---- state files: usage log and rollback register ---------------------------

def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _ts(s: str) -> float:
    return datetime.fromisoformat(str(s)).timestamp()


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def load_usage(path: Path) -> dict:
    """{"since", "last_run", "images": {id: {"last", "projects"}}}; {} when
    the collector never ran. Raises Unreadable on a broken file."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data.get("images"), dict):
            raise ValueError("no images map")
        _ts(data["since"]), _ts(data["last_run"])
        return data
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Unreadable(f"usage log {path}: {e}") from e


def collect(path: Path, cs: Iterable[Container], now: Optional[float] = None) -> dict:
    """Record which images containers use now. A gap longer than ``GAP_S``
    (worker down) restarts the coverage window; a broken file is moved aside
    and the window starts over (deletion then waits the full window)."""
    now = _now() if now is None else now
    try:
        data = load_usage(path)
    except Unreadable as e:
        log.warning("docker-gc: %s — starting over", e)
        try:
            path.replace(path.with_suffix(".broken"))
        except OSError:
            pass
        data = {}
    if not data or now - _ts(data["last_run"]) > GAP_S:
        data = {"since": _iso(now), "images": dict(data.get("images") or {})}
    imgs = data["images"]
    for c in cs:
        if not c.image.startswith("sha256:"):
            continue
        e = imgs.setdefault(c.image, {"last": _iso(now), "projects": []})
        e["last"] = _iso(now)
        p = c.labels.get(L_PROJECT)
        if p and p not in e["projects"]:
            e["projects"] = sorted([*e["projects"], p])
    data["last_run"] = _iso(now)
    _write_json(path, data)
    return data


def load_register(path: Path) -> list[dict]:
    """Rollback register: one JSON object per line. Missing = empty; a line
    that is not valid makes the whole register unreadable."""
    if not path.exists():
        return []
    out = []
    try:
        for n, ln in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not ln.strip():
                continue
            e = json.loads(ln)
            if not isinstance(e, dict) or not str(e.get("image") or "").strip():
                raise ValueError(f"line {n}: no image")
            _ts(e["at"])
            out.append(e)
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Unreadable(f"rollback register {path}: {e}") from e
    return out


def register(path: Path, image: str, project: str, service: str = "", task: Optional[int] = None,
             role: str = "rollback", now: Optional[float] = None) -> dict:
    e = {"image": image if image.startswith("sha256:") or len(image) < 64 else f"sha256:{image}",
         "project": project, "service": service, "task": task, "role": role,
         "at": _iso(_now() if now is None else now)}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(e, sort_keys=True) + "\n")
    return e


def snapshot(path: Path, project: str, tid: int, role: str, run: Runner = _run) -> list[dict]:
    """Register the images the project's running containers use now (before a
    deploy replaces them): the rollback states of this deploy."""
    out = []
    seen = set()
    for c in containers(run):
        if c.labels.get(L_PROJECT) != project or c.state != "running" or not c.image.startswith("sha256:") \
                or c.image in seen:
            continue
        seen.add(c.image)
        svc = c.labels.get("com.docker.compose.service") or c.name
        out.append(register(path, c.image, project, svc, tid, role))
    return out


def doc_mentions(roots: Iterable[Path]) -> dict[str, float]:
    """Image ids (12..64 hex) named in deploy/rollout notes -> newest mtime."""
    out: dict[str, float] = {}
    for root in roots:
        for pat in _DOC_GLOBS:
            for f in root.glob(pat):
                try:
                    text, mtime = f.read_text(encoding="utf-8", errors="replace"), f.stat().st_mtime
                except OSError as e:
                    raise Unreadable(f"{f}: {e}") from e
                for m in _HEX.finditer(text):
                    out[m.group(1)] = max(out.get(m.group(1), 0.0), mtime)
    return out


# ---- planning ---------------------------------------------------------------

@dataclass
class Action:
    kind: str              # container | network | image
    id: str
    name: str
    task: Optional[int]
    rule: str
    cmds: list[list[str]]
    size: int = 0

    def line(self) -> str:
        size = f", {_human(self.size)}" if self.size else ""
        task = f", task {self.task}" if self.task is not None else ""
        return f"{self.kind} {self.id.replace('sha256:', '')[:12]} ({self.name}{size}{task}) — {self.rule}"


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)   # only reported

    def __iadd__(self, other: "Plan") -> "Plan":
        self.actions += other.actions
        self.notes += other.notes
        return self


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _of(labels: dict, project: str, tid: Optional[int] = None) -> bool:
    if labels.get(L_PROJECT) != project:
        return False
    return tid is None or str(labels.get(L_TASK, "")) == str(int(tid))


def _id_match(img_id: str, tokens: Iterable[str]) -> Optional[str]:
    bare = img_id.replace("sha256:", "")
    for t in tokens:
        t = t.replace("sha256:", "")
        if len(t) >= 12 and bare.startswith(t):
            return t
    return None


@dataclass
class Protect:
    """Image protection from the register and the deploy notes."""
    register: list[dict] = field(default_factory=list)
    docs: dict[str, float] = field(default_factory=dict)

    def newest(self, img_id: str, project: Optional[str] = None) -> Optional[float]:
        ts = [_ts(e["at"]) for e in self.register if _id_match(img_id, [e["image"]])
              and (project is None or e.get("project") in (None, "", project))]
        hit = _id_match(img_id, self.docs)
        if hit:
            ts.append(self.docs[hit])
        return max(ts) if ts else None

    def registered(self, img_id: str, project: str) -> bool:
        return any(_id_match(img_id, [e["image"]]) and e.get("project") in (None, "", project)
                   for e in self.register)


def _rmi(img: Image) -> list[list[str]]:
    return [["docker", "rmi", t] for t in img.tags] + ([["docker", "rmi", img.id]] if not img.tags else [])


def _older(c: Container | Network, now: float, than_s: float) -> bool:
    return c.created is not None and now - c.created >= than_s


def _forgotten_db(c: Container, inv: Inventory, confirm: set[str], now: float) -> bool:
    """Running, but only a stage's test database: started by a stage that
    deploys nothing, not by Compose, over a day ago."""
    stage = c.labels.get(L_STAGE)
    tags = [t for i in inv.images if i.id == c.image for t in i.tags]
    return (c.state not in STOPPED and bool(stage) and stage not in confirm and L_COMPOSE not in c.labels
            and any(_repo_tag(t)[0].rsplit("/", 1)[-1] in THROWAWAY_IMAGES for t in tags) and _older(c, now, DAY))


def _scouts_own(labels: dict, project: str) -> bool:
    """Started by a scout. With a stage's or chat's label it is theirs, and
    ``at.scout`` only inherited from the image."""
    return (labels.get(L_PROJECT) == project and bool(labels.get(L_SCOUT))
            and not any(k in labels for k in (L_STAGE, L_CHAT, L_TASK, L_COMPOSE)))


def scout_plan(inv: Inventory, project: str, now: Optional[float] = None) -> Plan:
    """What scouts left behind a day ago, running or not: they work
    unattended and deploy nothing."""
    now = _now() if now is None else now
    plan = Plan()
    gone: set[str] = set()
    for c in inv.containers:
        if _scouts_own(c.labels, project) and _older(c, now, DAY):
            gone.add(c.id)
            plan.actions.append(Action("container", c.id, c.name, None, "Rest eines Scouts",
                                       [["docker", "rm", "-f", "-v", c.id]]))
    used = {n for c in inv.containers if c.id not in gone for n in c.networks}
    for n in inv.networks:
        if _scouts_own(n.labels, project) and n.name not in used and _older(n, now, DAY):
            plan.actions.append(Action("network", n.id, n.name, None, "Netz eines Scouts, ohne Container",
                                       [["docker", "network", "rm", n.id]]))
    return plan


def task_plan(inv: Inventory, project: str, tid: int, confirm_roles: Iterable[str] = (),
              protect: Optional[Protect] = None, now: Optional[float] = None, keep_s: float = 7 * DAY) -> Plan:
    """What to remove for a finished task (the caller checked its status and
    worktree)."""
    now = _now() if now is None else now
    protect = protect or Protect()
    plan = Plan()
    gone: set[str] = set()
    for c in inv.containers:
        if not _of(c.labels, project, tid):
            continue
        if _forgotten_db(c, inv, set(confirm_roles), now):
            gone.add(c.id)
            plan.actions.append(Action("container", c.id, c.name, tid, "vergessene Test-Datenbank des Tasks",
                                       [["docker", "rm", "-f", "-v", c.id]]))
            continue
        if c.state not in STOPPED:
            plan.notes.append(f"Container {c.name} läuft noch ({c.state}) — bleibt")
            continue
        gone.add(c.id)
        rule = "beendeter Container des Tasks" + (f", mit {len(c.anon_volumes)} anonymen Volume(s)"
                                                  if c.anon_volumes else "")
        plan.actions.append(Action("container", c.id, c.name, tid, rule, [["docker", "rm", "-v", c.id]]))
    rest = [c for c in inv.containers if c.id not in gone]
    used_nets = {n for c in rest for n in c.networks}          # network names
    for n in inv.networks:
        if not _of(n.labels, project, tid):
            continue
        if n.name in used_nets or n.attached:   # attached = running endpoints
            plan.notes.append(f"Netz {n.name} wird noch benutzt — bleibt")
            continue
        plan.actions.append(Action("network", n.id, n.name, tid, "Netz des Tasks, ohne Container",
                                   [["docker", "network", "rm", n.id]]))
    used_imgs = {c.image for c in rest}
    confirm = set(confirm_roles)
    for img in inv.images:
        if not _of(img.labels, project, tid):
            continue
        name = ", ".join(img.tags) or "ungetaggt"
        why = _image_blocker(img, used_imgs, protect, project, now, keep_s)
        if img.labels.get(L_STAGE) in confirm:
            why = why or "beim Deploy gebaut, nicht als Test-Image"
        elif not img.labels.get(L_STAGE):
            why = why or "nicht in einer Stufe gebaut"
        elif not all(_repo_tag(t)[0].startswith("task-") or _repo_tag(t)[1].startswith("task-") for t in img.tags):
            why = why or "eigener Name, kein Wegwerf-Image"
        if why:
            plan.notes.append(f"Image {img.id.replace('sha256:', '')[:12]} ({name}) bleibt: {why}")
            continue
        plan.actions.append(Action("image", img.id, name, tid, "Test-Image des Tasks", _rmi(img), img.size))
    used_vols = {v for c in rest for v in c.volumes}
    for v in inv.volumes:
        if _of(v.labels, project, tid):
            plan.notes.append(f"Volume {v.name} des Tasks{' (in Benutzung)' if v.name in used_vols else ''} "
                              "— benannte Volumes werden nur gemeldet")
    return plan


def _repo_tag(ref: str) -> tuple[str, str]:
    repo, _, tag = ref.rpartition(":")
    return repo, tag


def is_rollback(img: Image) -> bool:
    """Every tag marks a rollback state (or the task that built it)."""
    tags = [_repo_tag(t)[1] for t in img.tags]
    return any(_ROLLBACK_TAG.match(t) for t in tags) and all(_ROLLBACK_TAG.match(t) or _TASK_TAG.match(t)
                                                             for t in tags)


def _image_blocker(img: Image, used: set[str], protect: Protect, project: str, now: float,
                   keep_s: float) -> Optional[str]:
    if any(t.endswith(":latest") for t in img.tags):
        return ":latest"
    if img.id in used:
        return "von einem Container benutzt"
    newest = protect.newest(img.id, project)
    if newest is not None and now - newest < keep_s:
        return "im Rollback-Register oder in deploy*.md, Frist läuft"
    return None


def image_plan(inv: Inventory, project: str, usage: dict, protect: Protect, task_open: Callable[[int], bool],
               now: Optional[float] = None, keep_s: float = 7 * DAY) -> Plan:
    """Untagged images of the project and its rollback states, unused for
    ``keep_s``. ``task_open(tid)`` raises Unreadable when unsure: that image
    stays."""
    now = _now() if now is None else now
    plan = Plan()
    used = {c.image for c in inv.containers}
    seen = usage.get("images") or {}
    since = _ts(usage["since"]) if usage else None

    def own(img: Image) -> bool:
        return (img.labels.get(L_PROJECT) == project or protect.registered(img.id, project)
                or project in ((seen.get(img.id) or {}).get("projects") or []))

    repos = {_repo_tag(t)[0] for img in inv.images if own(img) for t in img.tags}
    stray, stray_size = 0, 0
    for img in inv.images:
        e = seen.get(img.id) or {}
        mine = own(img) or any(_repo_tag(t)[0] in repos for t in img.tags)
        if not img.tags and not mine:
            stray, stray_size = stray + 1, stray_size + img.size
            continue
        if not mine or (img.tags and not is_rollback(img)):
            continue
        if _image_blocker(img, used, protect, project, now, keep_s):
            continue
        if e.get("last"):
            if now - _ts(e["last"]) < keep_s:
                continue
        elif since is None or now - since < keep_s:
            continue               # use unknown: the collector has not watched long enough
        elif img.created is not None and now - img.created < keep_s:
            continue               # never seen in use, but younger than the window (yesterday's deploy)
        tid = str(img.labels.get(L_TASK) or "")
        tasks = {int(m) for t in img.tags for m in _TAG_TASK.findall(_repo_tag(t)[1])}
        if tid.isdigit():
            tasks.add(int(tid))
        name = ", ".join(img.tags) or "ungetaggt"
        try:
            busy = [t for t in sorted(tasks) if task_open(t)]
        except Unreadable as err:
            plan.notes.append(f"Image {name} bleibt: {err}")
            continue
        if busy:
            continue
        rule = (f"zuletzt benutzt {e['last'][:10]}" if e.get("last") else "seit Frist nie benutzt")
        plan.actions.append(Action("image", img.id, name, int(tid) if tid.isdigit() else None,
                                   f"{'Rollback-Stand' if img.tags else 'ungetaggt'}, {rule}", _rmi(img), img.size))
    if stray:
        plan.notes.append(f"{stray} ungetaggte Images ohne Zuordnung zum Projekt ({_human(stray_size)}) — nur gemeldet")
    return plan


def unlabeled(inv: Inventory, project: str) -> list[str]:
    """The project's stopped containers and unused networks without a task
    label of their own (from before the labels, or created outside a stage): reported."""
    used = {n for c in inv.containers for n in c.networks}
    out = [f"Container {c.name} ({c.state}) ohne eigenes Task-Label — nur gemeldet" for c in inv.containers
           if c.labels.get(L_PROJECT) == project and L_TASK not in c.labels and c.state in STOPPED]
    nets = [n.name for n in inv.networks if n.labels.get(L_PROJECT) == project and L_TASK not in n.labels
            and not n.attached and n.name not in used]
    if nets:
        out.append(f"{len(nets)} unbenutzte Netze ohne Task-Label: {', '.join(sorted(nets)[:15])} — nur gemeldet")
    return out


def task_ids(inv: Inventory, project: str) -> set[int]:
    out = set()
    for labels in [c.labels for c in inv.containers] + [n.labels for n in inv.networks] + \
                  [i.labels for i in inv.images]:
        t = str(labels.get(L_TASK, ""))
        if labels.get(L_PROJECT) == project and t.isdigit():
            out.add(int(t))
    return out


def leftover_folders(wt_root: Path, active: set[int], now: Optional[float] = None) -> list[str]:
    """Task folders without a worktree (files a container wrote as root):
    only reported, with size; written in the last 48 h is said."""
    now = _now() if now is None else now
    out = []
    if not wt_root.is_dir():
        return out
    for d in sorted(wt_root.iterdir()):
        if not d.name.isdigit() or int(d.name) in active or not d.is_dir():
            continue
        size, newest = 0, 0.0
        for p in d.rglob("*"):
            try:
                st = p.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                size += st.st_size
            newest = max(newest, st.st_mtime)
        recent = " (in den letzten 48 h beschrieben)" if now - newest < RECENT_S else ""
        out.append(f"Ordner {d} ({_human(size)}){recent} — nur gemeldet")
    return out


# ---- execution --------------------------------------------------------------

def execute(plan: Plan, mode: str, gclog: GcLog, run: Optional[Runner] = None) -> list[Action]:
    """Carry out (``on``) or only log (``dry-run``) the plan; returns what was
    (or would be) removed. A refusal is logged and skipped."""
    run = run or _run
    done = []
    for n in plan.notes:
        gclog("INFO", f"gemeldet: {n}")
    for a in plan.actions:
        if mode != "on":
            gclog("DRY", f"würde entfernen: {a.line()}")
            done.append(a)
            continue
        ok = True
        for cmd in a.cmds:
            try:
                r = run(cmd)
                err = "" if r.returncode == 0 else (r.stderr or "").strip()[:300]
            except (OSError, subprocess.SubprocessError) as e:
                err = str(e)
            if err:
                gclog("WARN", f"nicht entfernt: {a.line()}: {err}")
                ok = False
                break
        if ok:
            gclog("INFO", f"entfernt: {a.line()}")
            done.append(a)
    return done


# ---- disk watch -------------------------------------------------------------

def disk_pct(path: Path) -> float:
    u = shutil.disk_usage(path)
    return 100.0 * u.used / u.total if u.total else 0.0


def largest(dirs: Iterable[Path], top: int = 8) -> list[str]:
    rows: list[tuple[int, str]] = []
    for d in dirs:
        try:
            r = subprocess.run(["du", "-x", "-k", "-d", "1", str(d)], capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError):
            continue
        for ln in r.stdout.splitlines():
            kb, _, p = ln.partition("\t")
            if kb.isdigit() and p.rstrip("/") != str(d).rstrip("/"):
                rows.append((int(kb) * 1024, p))
    return [f"{_human(n)}  {p}" for n, p in sorted(rows, reverse=True)[:top]]


def disk_warning(path: Path, warn_pct: float, dirs: Iterable[Path], run: Runner = _run) -> Optional[tuple[str, str]]:
    pct = disk_pct(path)
    if pct < warn_pct:
        return None
    try:
        df = (run(["docker", "system", "df"]).stdout or "").strip()
    except (OSError, subprocess.SubprocessError) as e:
        df = f"docker system df: {e}"
    big = "\n".join(largest(dirs))
    return (f"⚠️ Platte zu {pct:.0f} % voll",
            f"{path}: {pct:.0f} % belegt (Warnung ab {warn_pct:.0f} %).\n\n{df}\n\nGrößte Ordner:\n{big or '—'}")


# ---- CLI: register a rollback state from a deploy ---------------------------

def gc_dir(control: Optional[Path] = None) -> Path:
    base = control or Path(os.environ.get("TASKS_CONTROL_DIR", "/control"))
    return base / "docker-gc"


def _label_from_env(key: str) -> str:
    for part in os.environ.get(LABELS_ENV, "").split(","):
        k, _, v = part.partition("=")
        if k == key:
            return v
    return ""


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m agent_team.worker.docker_gc",
                                 description="Rollback-Stand eines Deploys ins Register eintragen")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("register")
    r.add_argument("--image", required=True)
    r.add_argument("--project", default=_label_from_env(L_PROJECT))
    r.add_argument("--service", default="")
    r.add_argument("--task", type=int, default=int(_label_from_env(L_TASK) or 0) or None)
    r.add_argument("--role", default="rollback")
    a = ap.parse_args(argv)
    e = register(gc_dir() / "rollback.jsonl", a.image, a.project, a.service, a.task, a.role)
    print(json.dumps(e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
