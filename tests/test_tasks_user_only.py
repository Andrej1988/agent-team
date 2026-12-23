"""Whose click it is, and which card it was.

The tasks API is open to the internal network (worker, chat and stage
agents). Decisions that are the user's — releasing a deploy stage, picking an
answer, skipping, resuming, autopilot, plan and limits, deleting — are refused
there (403) and work from the browser. What the worker and the lead need
stays open. Card buttons name their question (attempt) or stage; an older
card, or one from before they did, changes nothing (409).
"""

from __future__ import annotations

import importlib
import json

import pytest
from fastapi.testclient import TestClient

from agent_team import decisions, projects
from agent_team.tasks import db, mirror, stage_result


@pytest.fixture()
def api(monkeypatch):
    """(user, agent): the browser behind the tunnel, a caller on the internal net."""
    monkeypatch.setenv("AT_ACCESS_TEAM", "example.cloudflareaccess.com")
    monkeypatch.setenv("AT_ACCESS_AUD", "aud")
    monkeypatch.setattr(db, "DEFAULT_AUTOPILOT", "off")
    db._ensured.clear()
    import agent_team.app as mod
    mod = importlib.reload(mod)
    monkeypatch.setattr(mod, "_internal_client", lambda r: r.headers.get("x-test-internal") == "1")
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    user = TestClient(mod.app, headers={"sec-fetch-site": "same-origin"})
    agent = TestClient(mod.app, headers={"x-test-internal": "1"})
    return user, agent


def _url(tid, tail=""):
    return f"/p/demo/api/tasks/{tid}{tail}"


def _plan(roles):
    body = {"exit_criteria": ["tests green"], "max_rounds": 3, "max_stages": 12, "budget_usd": None,
            "stages": [{"role": r, "goal": "g"} for r in roles], "rationale": "because", "conclusion": None}
    return f"# Plan\n```json\n{json.dumps(body)}\n```\n"


def _pipeline(roles):
    t = db.create_task("t", "details", 2, ["demo-monitoring"])
    db.request_plan(t["id"])
    assert db.complete_plan(t["id"], _plan(roles))["status"] == "plan_ready"
    return t["id"]


def _result(verdict="pass", **extra):
    body = {"verdict": verdict, "summary": "ok", "findings": [], "questions": [], "artifacts": [], "next_hint": "",
            **extra}
    return f"# Stage result\n```json\n{json.dumps(body)}\n```\n"


def _finish_running(tid, text=None):
    s = next(s for s in db.list_stages(tid) if s["status"] == "running")
    return db.complete_stage(tid, s["seq"], s["attempt"], text or _result())


def _asking(tid, seq=1, **extra):
    """Stage ``seq`` runs and ends with a question; returns its row."""
    assert db.request_next_stage(tid)["status"] == "running"
    assert _finish_running(tid, _result("needs_input", questions=["A oder B?"], **extra))["status"] == "awaiting_input"
    return db.get_stage(tid, seq)


def _before_release():
    """implementation + review done, the release stage (confirm role) is next."""
    tid = _pipeline(["implementation-engineer", "integration-ops"])
    for _ in range(2):
        db.request_next_stage(tid)
        assert _finish_running(tid)["status"] == "plan_ready"
    nxt = next(s for s in db.list_stages(tid) if s["status"] == "pending")
    assert nxt["role"] == "integration-ops"
    return tid, nxt["seq"]


def _decisions():
    return [r["text"] for r in decisions.recent(projects.current().control_dir)]


# ---- the user's click only -------------------------------------------------

def test_release_stage_starts_only_by_the_users_click(api):
    user, agent = api
    tid, seq = _before_release()
    r = agent.post(_url(tid, "/stages/next"), json={"seq": seq})
    assert r.status_code == 403 and "User" in r.json()["detail"]
    assert db.get_task(tid)["status"] == "plan_ready"
    r = user.post(_url(tid, "/stages/next"), json={"seq": seq})
    assert r.status_code == 200 and r.json()["status"] == "running"


def test_agent_may_start_an_ordinary_stage(api):
    _, agent = api
    tid = _pipeline(["implementation-engineer", "test-engineer"])
    r = agent.post(_url(tid, "/stages/next"), json={"seq": 1})
    assert r.status_code == 200 and r.json()["status"] == "running"


def test_answer_option_is_the_users_tap(api):
    user, agent = api
    tid = _pipeline(["quant"])
    st = _asking(tid, options=["Ja, löschen", "Nein"])
    body = {"index": 0, "attempt": st["attempt"]}
    assert agent.post(_url(tid, "/stages/1/answer-option"), json=body).status_code == 403
    assert db.get_stage(tid, 1)["status"] == "awaiting_input" and _decisions() == []
    r = user.post(_url(tid, "/stages/1/answer-option"), json=body)
    assert r.status_code == 200 and r.json()["status"] == "running"
    assert db.get_stage(tid, 1)["pending_answer"] == "Entscheidung des Users: Ja, löschen"
    assert _decisions() == [f"#{tid} Stufe 1 — gewählt: Ja, löschen"]


def test_autopilot_plan_skip_resume_delete_are_the_users(api):
    user, agent = api
    tid = _pipeline(["implementation-engineer", "test-engineer"])
    plan = {"stages": [{"role": "implementation-engineer", "goal": "anders"}], "budget_usd": 500}
    calls = [
        ("post", "/autopilot", {"level": "full-bots"}),
        ("put", "/plan", plan),
        ("post", "/stages/1/skip", None),
    ]
    for method, tail, body in calls:
        r = agent.request(method, _url(tid, tail), json=body)
        assert r.status_code == 403, (tail, r.text)
        assert "nur per Klick" in r.json()["detail"]
    t = db.get_task(tid)
    assert t["autopilot"] == "off" and t["budget_usd"] is None
    assert [s["status"] for s in db.list_stages(tid)][0] == "pending"
    for method, tail, body in calls:
        assert user.request(method, _url(tid, tail), json=body).status_code == 200, tail
    t = db.get_task(tid)
    assert t["autopilot"] == "full-bots" and t["budget_usd"] == 500
    # stopped by the user: only the user lets it go on, only the user deletes it
    assert db.set_autopilot(tid, "off") and db.stop_pipeline(tid)["status"] == "blocked"
    assert agent.post(_url(tid, "/resume")).status_code == 403
    assert db.get_task(tid)["status"] == "blocked"
    assert user.post(_url(tid, "/resume")).json()["status"] == "plan_ready"
    assert agent.delete(_url(tid)).status_code == 403
    assert db.get_task(tid) is not None
    assert user.delete(_url(tid)).status_code == 204
    assert db.get_task(tid) is None


# ---- an answer an agent passes on -------------------------------------------

def test_agent_answer_is_marked_and_no_user_decision(api):
    user, agent = api
    tid = _pipeline(["quant"])
    _asking(tid)
    r = agent.post(_url(tid, "/stages/1/answer"), json={"text": "nimm B"})
    assert r.status_code == 200 and r.json()["status"] == "running"
    answer = db.get_stage(tid, 1)["pending_answer"]
    assert answer.startswith(stage_result.AGENT_ANSWER_MARK) and answer.endswith("nimm B")
    assert "Entscheidung des Users" not in answer
    # the trail says who answered; lead and scouts do not get it as a decision
    control = projects.current().control_dir
    row, = decisions.recent(control)
    assert row["text"] == f"#{tid} Stufe 1 — Antwort über Agent: nimm B" and row["by"] == "agent"
    assert "nimm B" not in decisions.prompt_section(control)
    # (how the worker words it for the stage: tests/worker/test_pipeline.py)
    # the user's own text stays the user's answer
    _finish_running(tid, _result("needs_input", questions=["Und jetzt?"]))
    assert user.post(_url(tid, "/stages/1/answer"), json={"text": "weiter"}).status_code == 200
    assert db.get_stage(tid, 1)["pending_answer"] == "weiter"
    assert _decisions()[1:] == [f"#{tid} Stufe 1 — Antwort: weiter"]
    assert "Antwort: weiter" in decisions.prompt_section(control)


def test_agent_cannot_answer_where_options_are_offered(api):
    user, agent = api
    tid = _pipeline(["quant"])
    st = _asking(tid, options=["Ja, löschen", "Nein"])
    r = agent.post(_url(tid, "/stages/1/answer"), json={"text": "Ja, löschen"})
    assert r.status_code == 403 and "nur der User" in r.json()["detail"]
    assert db.get_stage(tid, 1)["status"] == "awaiting_input"
    # "Eigene Antwort schreiben" in the app still goes through
    r = user.post(_url(tid, "/stages/1/answer"), json={"text": "weder noch", "attempt": st["attempt"]})
    assert r.status_code == 200 and db.get_stage(tid, 1)["pending_answer"] == "weder noch"


def test_agent_cannot_answer_a_release_stage(api):
    user, agent = api
    tid, seq = _before_release()
    db.request_next_stage(tid)                     # the user's click
    _finish_running(tid, _result("needs_input", questions=["Jetzt deployen?"]))
    assert db.get_stage(tid, seq)["status"] == "awaiting_input"
    assert agent.post(_url(tid, f"/stages/{seq}/answer"), json={"text": "ja"}).status_code == 403
    assert user.post(_url(tid, f"/stages/{seq}/answer"), json={"text": "ja"}).status_code == 200


def test_agent_cannot_retry_what_the_user_stopped(api):
    """/retry is no way around /resume or the release click."""
    user, agent = api
    tid, seq = _before_release()
    db.request_next_stage(tid)                     # the user's click
    assert db.stop_pipeline(tid)["status"] == "blocked"
    assert db.get_stage(tid, seq)["status"] == "failed"
    assert agent.post(_url(tid, "/resume")).status_code == 403
    r = agent.post(_url(tid, f"/stages/{seq}/retry"))
    assert r.status_code == 403 and "nur per Klick" in r.json()["detail"]
    assert db.get_stage(tid, seq)["status"] == "failed" and db.get_task(tid)["status"] == "blocked"
    r = user.post(_url(tid, f"/stages/{seq}/retry"))
    assert r.status_code == 200 and db.get_stage(tid, seq)["status"] == "running"


def test_agent_cannot_retry_a_stage_that_reported_blocked(api):
    user, agent = api
    tid, seq = _before_release()
    db.request_next_stage(tid)                     # the user's click
    _finish_running(tid, _result("blocked"))
    assert db.stage_retryable(db.get_task(tid)["status"], db.get_stage(tid, seq), db.list_stages(tid))
    assert agent.post(_url(tid, f"/stages/{seq}/retry")).status_code == 403
    assert db.get_stage(tid, seq)["status"] == "done"
    assert user.post(_url(tid, f"/stages/{seq}/retry")).status_code == 200
    assert db.get_stage(tid, seq)["status"] == "running"


def test_agent_does_not_go_on_past_a_budget_pause(api):
    """„Trotzdem jetzt weiter“ is the user's button."""
    user, agent = api
    tid = _pipeline(["implementation-engineer", "test-engineer"])
    with db._tx() as cx:
        db._set_paused(cx, tid, "Budget: Tageslimit erreicht")
    go = mirror.available_actions(db.get_task(tid), db.list_stages(tid))[0]
    assert go["label"] == "Trotzdem jetzt weiter" and go["data"] == f"next:{tid}:1"
    r = agent.post(_url(tid, "/stages/next"), json={"seq": 1})
    assert r.status_code == 403 and "pausiert" in r.json()["detail"]
    assert db.get_task(tid)["paused_reason"] and db.get_stage(tid, 1)["status"] == "pending"
    assert user.post(_url(tid, "/stages/next"), json={"seq": 1}).json()["status"] == "running"
    assert not db.get_task(tid)["paused_reason"]


# ---- what the worker and the lead need stays open ---------------------------

def test_worker_and_lead_routes_stay_open_for_agents(api):
    _, agent = api
    # worker: auto-retry of a stage / a planning run that hit the usage limit
    tid = _pipeline(["implementation-engineer", "test-engineer"])
    db.request_next_stage(tid)
    s = db.get_stage(tid, 1)
    db.fail_stage(tid, 1, s["attempt"], "usage limit reached")
    r = agent.post(_url(tid, "/stages/1/retry"))
    assert r.status_code == 200 and db.get_stage(tid, 1)["status"] == "running"
    r = agent.post(_url(tid, "/plan/retry"))
    assert r.status_code == 409                    # reached the transition, which refuses a running task
    # worker callbacks
    s = db.get_stage(tid, 1)
    assert agent.post(_url(tid, "/stages/1/complete"),
                      json={"attempt": s["attempt"], "output": _result()}).status_code == 200
    # lead: stop is nobody's privilege, closing its own idea neither
    assert agent.post(_url(tid, "/stop")).status_code == 200
    idea = db.create_task("Idee", "x\n\n(Folge-Task von #1)", 2, [])
    assert agent.post(_url(idea["id"], "/close"), json={"reason": "erledigt sich"}).status_code == 200
    assert db.get_task(idea["id"])["status"] == "closed"
    # ... and reading, creating, proposing
    assert agent.get(_url(tid, "/stages")).status_code == 200
    assert agent.get(_url(tid, "/actions")).status_code == 200
    new = agent.post("/p/demo/api/tasks", json={"title": "Ganz anderes Thema", "details": "d"})
    assert new.status_code == 201
    assert agent.post(_url(new.json()["id"], "/propose"), json={"note": "lohnt sich"}).status_code == 200


def test_local_mode_browser_counts_as_the_user(monkeypatch):
    """Without Docker the browser is "local" on the main port, agents come in
    on the internal port: the same split, nothing is locked for the user."""
    monkeypatch.setenv("AT_LOCAL", "1")
    monkeypatch.setenv("AT_INTERNAL_PORT", "8701")
    monkeypatch.setattr(db, "DEFAULT_AUTOPILOT", "off")
    db._ensured.clear()
    import agent_team.app as mod
    mod = importlib.reload(mod)
    try:
        monkeypatch.setattr(mod, "_loopback", lambda r: True)
        monkeypatch.setattr(mod, "_local_port", lambda r: 8701 if r.headers.get("x-test-internal") else 8700)
        user = TestClient(mod.app, base_url="http://localhost", headers={"sec-fetch-site": "same-origin"})
        agent = TestClient(mod.app, base_url="http://localhost", headers={"x-test-internal": "1"})
        tid, seq = _before_release()
        assert agent.post(_url(tid, "/autopilot"), json={"level": "full-bots"}).status_code == 403
        assert agent.post(_url(tid, "/stages/next"), json={"seq": seq}).status_code == 403
        assert user.post(_url(tid, "/autopilot"), json={"level": "full-bots"}).status_code == 200
        assert user.post(_url(tid, "/stages/next"), json={"seq": seq}).json()["status"] == "running"
    finally:
        monkeypatch.delenv("AT_LOCAL")
        monkeypatch.delenv("AT_INTERNAL_PORT")
        importlib.reload(mod)


# ---- cards that are no longer about the current state ------------------------

def test_option_button_of_an_older_question_answers_nothing(api):
    user, _ = api
    tid = _pipeline(["quant"])
    first = _asking(tid, options=["Nicht länger warten, jetzt weitermachen"])
    old_card = next(a["data"] for a in mirror.available_actions(db.get_task(tid), db.list_stages(tid)))
    assert old_card == f"opt:{tid}:1:{first['attempt']}:0"
    # the stage goes on and comes back with another question: same stage, same index
    db.answer_stage(tid, 1, "weiter")
    _finish_running(tid, _result("needs_input", questions=["Wirklich löschen?"], options=["Ja, alles löschen"]))
    second = db.get_stage(tid, 1)
    assert second["attempt"] == first["attempt"] + 1
    new_card = mirror.available_actions(db.get_task(tid), db.list_stages(tid))[0]["data"]
    assert new_card == f"opt:{tid}:1:{second['attempt']}:0" != old_card
    url = _url(tid, "/stages/1/answer-option")
    r = user.post(url, json={"index": 0, "attempt": first["attempt"]})      # tap on the old card
    assert r.status_code == 409 and "überholt" in r.json()["detail"]
    r = user.post(url, json={"index": 0})                                   # card from before attempts
    assert r.status_code == 409 and "überholt" in r.json()["detail"]
    assert db.get_stage(tid, 1)["status"] == "awaiting_input" and _decisions() == []
    # "Eigene Antwort schreiben" of the old card: its text was for the old question
    r = user.post(_url(tid, "/stages/1/answer"), json={"text": "ja", "attempt": first["attempt"]})
    assert r.status_code == 409 and db.get_stage(tid, 1)["status"] == "awaiting_input"
    r = user.post(url, json={"index": 0, "attempt": second["attempt"]})
    assert r.status_code == 200
    assert db.get_stage(tid, 1)["pending_answer"] == "Entscheidung des Users: Ja, alles löschen"


def test_next_button_of_an_earlier_stage_does_not_release_a_later_one(api):
    user, _ = api
    tid = _pipeline(["implementation-engineer", "integration-ops"])
    old_card = mirror.available_actions(db.get_task(tid), db.list_stages(tid))[0]["data"]
    assert old_card == f"next:{tid}:1"
    for _ in range(2):                              # stages 1 and 2 ran some other way
        db.request_next_stage(tid)
        _finish_running(tid)
    release = mirror.available_actions(db.get_task(tid), db.list_stages(tid))[0]
    assert release["data"] == f"next:{tid}:3" and release["label"].endswith("freigeben")
    url = _url(tid, "/stages/next")
    r = user.post(url, json={"seq": 1})                                     # the card of stage 1
    assert r.status_code == 409 and "überholt" in r.json()["detail"]
    r = user.post(url)                                                      # card from before: no stage named
    assert r.status_code == 409 and "überholt" in r.json()["detail"]
    r = user.post(url, json={"seq": 0})                                     # "Weiter" of a finished plan
    assert r.status_code == 409
    assert db.get_task(tid)["status"] == "plan_ready"
    assert all(s["status"] != "running" for s in db.list_stages(tid))
    assert user.post(url, json={"seq": 3}).json()["status"] == "running"


def test_stage_zero_means_nothing_pending(monkeypatch):
    """"Weiter" of a plan without pending stages sends 0: it never starts one."""
    monkeypatch.setattr(db, "DEFAULT_AUTOPILOT", "off")
    tid = _pipeline(["implementation-engineer"])
    with pytest.raises(db.TransitionError):
        db.request_next_stage(tid, expect_seq=0)
    assert db.get_task(tid)["status"] == "plan_ready"
    assert db.request_next_stage(tid, expect_seq=1)["status"] == "running"
