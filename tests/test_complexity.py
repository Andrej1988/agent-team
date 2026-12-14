"""Task complexity -> model per role tier (agent_team/complexity.py)."""

from __future__ import annotations

import importlib

from fastapi.testclient import TestClient

from agent_team import complexity as cx
from agent_team.tasks import db, stage_result
from test_pipeline_backend import plan_text
from test_task_chat import lead_project  # noqa: F401 — fixture


def test_matrix_and_tiers():
    assert cx.tier_of("heavy", None) == "heavy"
    assert cx.tier_of("schwer", "sonnet") == "heavy"
    assert cx.tier_of(None, "opus") == "heavy"
    assert cx.tier_of(None, "claude-haiku-5-5") == "light"
    assert cx.tier_of(None, None) == "normal"
    task = {"complexity": "low"}
    st = {"seq": 1, "role": "quant"}
    assert cx.stage_model(task, st, [], "heavy", "opus") == "sonnet"
    assert cx.stage_model(task, st, [], "light", None) == "haiku"
    assert cx.stage_model({"complexity": "medium"}, st, [], "heavy", None) == "opus"
    assert cx.stage_model({"complexity": "medium"}, st, [], "normal", None) == "sonnet"
    assert cx.stage_model({"complexity": None}, st, [], "heavy", "opus") is None


def test_escalation_after_fail_verdicts():
    task = {"complexity": "low"}
    st = {"seq": 3, "role": "implementation-engineer"}
    # an earlier stage of the same role failed -> one level up
    prev = [{"seq": 1, "role": "implementation-engineer", "verdict": "fail"}]
    assert cx.stage_model(task, st, prev, "normal", None) == "sonnet"  # medium x normal
    assert cx.stage_model(task, st, prev, "heavy", None) == "opus"
    # reviewer rejected twice -> up; once -> not
    one = [{"seq": 1, "role": "reviewer", "verdict": "fail"}]
    assert cx.escalation(st, one) == 0
    assert cx.escalation(st, one + [{"seq": 2, "role": "reviewer", "verdict": "fail"}]) == 1
    # crashes (status failed, no verdict) do not escalate
    assert cx.escalation(st, [{"seq": 1, "role": "implementation-engineer", "status": "failed"}]) == 0
    # high stays high
    assert cx.escalated("high", 1) == "high"


def test_stage_model_order_and_backend_pin():
    # imported here: worker modules read their env at import (tests/worker/conftest.py)
    from agent_team.worker import pipeline
    role = pipeline.Role(id="quant", label="Q", kind="advise", default_model="opus", body="", tier="heavy")
    assert pipeline.stage_model({}, role, "sonnet", "opus", complexity_model="sonnet") == "sonnet"
    assert pipeline.stage_model({"model": "opus"}, role, "sonnet", "opus", complexity_model="sonnet") == "opus"
    assert pipeline.stage_model({}, role, "sonnet", "opus") == "opus"
    # Codex plan: the Claude alias from the matrix is skipped, the plan model runs
    backend = lambda m: "codex" if m.startswith("gpt") else "claude"  # noqa: E731
    assert pipeline.stage_model({}, role, "sonnet", "opus", plan_model="gpt-6", backend_of=backend,
                                complexity_model="sonnet") == "gpt-6"


def test_parse_complexity_lines():
    assert db.parse_complexity("# Refined spec\nx\nKomplexität: mittel — neue Logik in 3 Dateien\n- a") == \
        ("medium", "neue Logik in 3 Dateien")
    assert db.parse_complexity("**Komplexität:** hoch (Datenrisiko)") == ("high", "Datenrisiko")
    assert db.parse_complexity("Complexity: low") == ("low", "")
    assert db.parse_complexity("keine Angabe") is None


def test_user_choice_sticks_and_estimates_fill():
    t = db.create_task("t", "d", 2, [])
    t = db.propose_task(t["id"], "weil", "low", "kleiner Fix")
    assert t["complexity"] == "low" and t["complexity_note"] == "Lead: kleiner Fix"
    assert db.set_complexity(t["id"], "high", "Du", by="user")["complexity"] == "high"
    assert db.set_complexity(t["id"], "low", "Lead: doch klein", by="agent") is None
    assert db.get_task(t["id"])["complexity"] == "high"
    # refine line sets it when nobody chose
    t2 = db.create_task("t2", "d", 2, [])
    with db._connect() as c:
        c.execute("UPDATE tasks SET status='refining' WHERE id=?", (t2["id"],))
    t2 = db.complete_refine(t2["id"], "# Refined spec\nKomplexität: hoch — neues Modell")
    assert t2["complexity"] == "high" and t2["complexity_note"].startswith("Ausarbeitung")


def test_plan_fills_missing_complexity_only():
    assert stage_result.parse_plan(
        "# Plan\n```json\n{\"stages\": [], \"complexity\": \"medium\"}\n```")["complexity"] == "medium"
    t = db.create_task("t", "d", 2, ["demo-monitoring"])
    db.request_plan(t["id"])
    body = plan_text([{"role": "implementation-engineer", "goal": "g"}]).replace(
        '"rationale"', '"complexity": "low", "complexity_reason": "klein", "rationale"')
    t = db.complete_plan(t["id"], body)
    assert db.get_task(t["id"])["complexity"] == "low"
    t3 = db.create_task("t3", "d", 2, ["demo-monitoring"], complexity="high", complexity_by="user")
    db.request_plan(t3["id"])
    db.complete_plan(t3["id"], body)
    assert db.get_task(t3["id"])["complexity"] == "high"


def test_proposal_card_and_start_with_level(lead_project, monkeypatch):  # noqa: F811
    p, posts = lead_project
    monkeypatch.setenv("AT_ACCESS_TEAM", "example.cloudflareaccess.com")
    monkeypatch.setenv("AT_ACCESS_AUD", "aud")
    import agent_team.app as mod
    mod = importlib.reload(mod)
    monkeypatch.setattr(mod, "_internal_client", lambda r: False)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    from agent_team.chat import web as chat_web
    sent = []

    async def fwd(method, path, body=None):
        sent.append(body)
        return {}
    monkeypatch.setattr(chat_web, "_forward", fwd)
    c = TestClient(mod.app)
    t = db.create_task("Neu", "d", 2, ["demo-lstm"])
    r = c.post(f"/p/demo/api/tasks/{t['id']}/propose",
               json={"note": "weil", "complexity": "mittel", "complexity_reason": "drei Dateien"})
    assert r.status_code == 200 and r.json()["complexity"] == "medium"
    card = sent[-1]
    assert "Komplexität: **mittel**" in card["text"]
    datas = [b["data"] for row in card["buttons"] for b in row]
    assert f"start:{t['id']}" in datas and f"start:{t['id']}:low" in datas and f"start:{t['id']}:high" in datas
    r = c.post(f"/p/demo/api/tasks/{t['id']}/plan", json={"complexity": "low"})
    assert r.status_code == 200
    got = db.get_task(t["id"])
    assert got["complexity"] == "low" and got["complexity_by"] == "user"
    assert c.post(f"/p/demo/api/tasks/{t['id']}/complexity", json={"complexity": "egal"}).status_code == 400
