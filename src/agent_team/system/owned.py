"""Which containers belong to a chat or task, and their summed usage (pure, no I/O)."""

from __future__ import annotations

from dataclasses import dataclass

from ..worker.docker_gc import L_CHAT, L_COMPOSE, L_PROJECT, L_TASK


@dataclass(frozen=True)
class Owner:
    project: str
    chat: str | None = None
    task_id: int | None = None


def owns(labels: dict[str, str], owner: Owner) -> bool:
    """Started by the owner itself: no service, and nothing a service started. A
    chat's name goes before a task's number, which may be that of the image."""
    labels = labels or {}
    if L_COMPOSE in labels or labels.get(L_PROJECT) != owner.project:
        return False
    if owner.chat is not None and labels.get(L_CHAT):
        return labels[L_CHAT] == owner.chat
    return owner.task_id is not None and labels.get(L_TASK) == str(owner.task_id)


def summarize(rows: list[dict], owner: Owner) -> dict:
    mine = [r for r in rows
            if r.get("status") in ("running", "paused") and owns(r.get("labels") or {}, owner)]
    containers = [{
        "name": r.get("name"), "status": r.get("status"), "started_at": r.get("started_at", ""),
        "cpu_cores": round(r.get("cpu_pct", 0.0) / 100, 2),
        "mem_mb": r.get("mem_mb", 0.0), "mem_limit_mb": r.get("mem_limit_mb", 0.0),
    } for r in mine]
    return {
        "count": len(mine),
        "running": sum(1 for r in mine if r["status"] == "running"),
        "paused": sum(1 for r in mine if r["status"] == "paused"),
        "cpu_cores": round(sum(c["cpu_cores"] for c in containers), 2),
        "mem_mb": round(sum(c["mem_mb"] for c in containers), 1),
        "mem_limit_mb": round(sum(c["mem_limit_mb"] for c in containers), 1),
        "containers": containers,
    }
