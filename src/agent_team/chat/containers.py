"""Pause / resume the containers a chat (or task chat) started itself.

Candidates come from ``docker ps`` on the project's Docker proxy; each one is
checked with ``docker inspect``: it must belong to the owner (``owned.owns``
on its labels) and sit in the agent slice (``AT_DOCKER_LIMITS.cgroup_parent``)
before it is paused or unpaused. Containers are found by labels every time,
never by remembered ids, so resuming works after a restart. Per-container
errors (gone in between, proxy refused) are reported as skipped; this never
raises.
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Optional

from .. import guard
from ..system.owned import Owner, owns
from ..worker.docker_gc import L_PROJECT, LABELS_ENV

TIMEOUT_S = 30


def _slice() -> Optional[str]:
    try:
        return json.loads(os.environ.get(guard.LIMITS_ENV) or "{}").get("cgroup_parent") or None
    except (ValueError, AttributeError):
        return None


def _env(project: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != LABELS_ENV}  # the service labels nothing
    env.update(guard.docker_env(project))
    return env


def _err(p) -> str:
    return ((p.stderr or p.stdout or "").strip().splitlines() or ["docker-Fehler"])[-1][:200]


def pause(owner: Owner, on: bool, run=subprocess.run) -> dict:
    """``on``: pause running owned containers; else unpause paused ones.
    Returns ``{"done": [name], "skipped": [{"name", "reason"}]}``."""
    done: list[str] = []
    skipped: list[dict] = []
    env = _env(owner.project)

    def docker(*args):
        return run(["docker", *args], capture_output=True, text=True, env=env, timeout=TIMEOUT_S)

    try:
        p = docker("ps", "-a", "--filter", f"label={L_PROJECT}={owner.project}", "--format", "{{json .}}")
    except (OSError, subprocess.SubprocessError) as e:
        return {"done": [], "skipped": [{"name": "", "reason": f"docker nicht erreichbar: {e}"}]}
    if p.returncode != 0:
        return {"done": [], "skipped": [{"name": "", "reason": _err(p)}]}
    ids = []
    for line in (p.stdout or "").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("ID"):
            ids.append((row["ID"], str(row.get("Names") or row["ID"])))

    want = "running" if on else "paused"
    sl = _slice()
    for cid, name in ids:
        try:
            p = docker("inspect", cid)
            if p.returncode != 0:
                skipped.append({"name": name, "reason": _err(p)})
                continue
            info = (json.loads(p.stdout or "[]") or [{}])[0]
            name = (info.get("Name") or name).lstrip("/")
            if not owns((info.get("Config") or {}).get("Labels") or {}, owner):
                continue                                  # not ours: not touched, not reported
            if (info.get("State") or {}).get("Status") != want:
                continue                                  # already in the target state, or stopped
            if not sl:
                skipped.append({"name": name, "reason": "kein Slice konfiguriert"})
                continue
            if (info.get("HostConfig") or {}).get("CgroupParent") != sl:
                skipped.append({"name": name, "reason": "nicht im Agenten-Slice"})
                continue
            p = docker("pause" if on else "unpause", cid)
            if p.returncode != 0:
                skipped.append({"name": name, "reason": _err(p)})
                continue
            done.append(name)
        except (OSError, subprocess.SubprocessError, ValueError, IndexError, AttributeError) as e:
            skipped.append({"name": name, "reason": str(e)[:200] or type(e).__name__})
    return {"done": done, "skipped": skipped}
