from agent_team.system import owned
from agent_team.system.owned import Owner


def row(name, state, cpu, mem, labels, limit=1024.0):
    return {"name": name, "status": state, "started_at": "2026-01-01T00:00:00Z", "cpu_pct": cpu,
            "mem_mb": mem, "mem_limit_mb": limit, "labels": labels}


def test_owns_by_chat():
    assert owned.owns({"at.project": "demo", "at.chat": "c1"}, Owner("demo", "c1", None))
    assert not owned.owns({"at.project": "demo", "at.chat": "c2"}, Owner("demo", "c1", None))


def test_owns_task_by_task_label():
    labels = {"at.project": "demo", "at.task": "7", "at.stage": "build"}
    assert owned.owns(labels, Owner("demo", None, 7))
    assert not owned.owns(labels, Owner("demo", None, 8))


def test_not_owned_other_project():
    assert not owned.owns({"at.project": "other", "at.chat": "c1"}, Owner("demo", "c1", None))


def test_compose_never_owned():
    labels = {"at.project": "demo", "at.chat": "c1", "com.docker.compose.project": "x"}
    assert not owned.owns(labels, Owner("demo", "c1", None))


def test_summarize_sums_and_skips_exited():
    lab = {"at.project": "demo", "at.chat": "c1"}
    rows = [row("a", "running", 150.0, 100.0, lab), row("b", "paused", 50.0, 50.0, lab),
            row("c", "exited", 90.0, 10.0, lab), row("d", "running", 10.0, 1.0, {"at.project": "x"})]
    s = owned.summarize(rows, Owner("demo", "c1", None))
    assert (s["count"], s["running"], s["paused"]) == (2, 1, 1)
    assert s["cpu_cores"] == 2.0 and s["mem_mb"] == 150.0 and s["mem_limit_mb"] == 2048.0
    assert [c["name"] for c in s["containers"]] == ["a", "b"]
    assert s["containers"][0]["cpu_cores"] == 1.5


def test_summarize_empty():
    s = owned.summarize([], Owner("demo", "c1", None))
    assert s["count"] == 0 and s["containers"] == [] and s["cpu_cores"] == 0.0
