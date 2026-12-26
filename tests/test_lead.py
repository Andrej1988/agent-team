"""Tasks v2 lead: propose / park, the start route refuses agents, the lead
channel records button taps."""

from __future__ import annotations

import dataclasses
import importlib

import pytest
from fastapi.testclient import TestClient

from agent_team import decisions, projects
from agent_team.chat import log as chatlog
from agent_team.tasks import db


@pytest.fixture()
def app_client(monkeypatch, demo_project):
    monkeypatch.setenv("AT_ACCESS_TEAM", "example.cloudflareaccess.com")
    monkeypatch.setenv("AT_ACCESS_AUD", "aud")
    import agent_team.app as mod
    mod = importlib.reload(mod)
    from agent_team.chat import web

    from agent_team.tasks import mirror
    monkeypatch.setattr(projects, "DATA_ROOT", demo_project.data_dir)
    monkeypatch.setattr(projects, "_task_cache", (-1.0, {}))
    monkeypatch.setattr(mirror, "_post", lambda *a: None)
    lead = projects.Channel(id="demo-lead", project="demo", label="Lead", cwd="/tmp", lead=True)
    p = dataclasses.replace(demo_project, channels=(lead,))
    projects.register(p)
    monkeypatch.setattr(projects, "all_projects", lambda: [p])
    calls = []

    async def fake_forward(method, path, body=None):
        calls.append((method, path, body))
        return {"seq": len(calls)}

    monkeypatch.setattr(web, "_forward", fake_forward)
    return mod, TestClient(mod.app, headers={"sec-fetch-site": "same-origin"}), calls


def test_propose_posts_card_and_shows_zur_freigabe(app_client, monkeypatch):
    mod, c, calls = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    tid = c.post("/p/demo/api/tasks", json={"title": "Idee", "repos": ["demo-monitoring"]}).json()["id"]
    r = c.post(f"/p/demo/api/tasks/{tid}/propose", json={"note": "lohnt sich, weil …"})
    assert r.status_code == 200, r.text
    assert r.json()["proposed_at"] and r.json()["lead_note"] == "lohnt sich, weil …"
    method, path, body = calls[-1]
    assert path == "/channels/demo-lead/alert"
    assert [b["data"] for row in body["buttons"] for b in row] == [
        f"start:{tid}", f"start:{tid}:low", f"start:{tid}:medium", f"start:{tid}:high",
        f"discuss:{tid}", f"park:{tid}", f"close:{tid}"]


def test_agents_cannot_start_a_task(app_client, monkeypatch):
    mod, c, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    tid = c.post("/p/demo/api/tasks", json={"title": "Idee", "repos": ["demo-monitoring"]}).json()["id"]
    r = c.post(f"/p/demo/api/tasks/{tid}/plan")
    assert r.status_code == 403 and "Klick" in r.json()["detail"]
    # the user (Access) can
    monkeypatch.setattr(mod, "_internal_client", lambda r: False)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    assert c.post(f"/p/demo/api/tasks/{tid}/plan").json()["status"] == "planning"


def test_lead_channel_records_taps(app_client, monkeypatch):
    mod, c, calls = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: False)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    r = c.post("/api/service/demo-lead/command", json={"text": "start:3", "label": "Freigeben & starten",
                                                           "button_seq": 9})
    assert r.status_code == 200, r.text
    assert calls[-1][1] == "/channels/demo-lead/command"
    # The web app writes the decision itself (agent-team-chat only reads the
    # file); the card's title comes from the transcript.
    control = projects.get("demo").control_dir
    row, = decisions.recent(control)
    assert (row["text"], row["channel"], row["data"]) == ("Lead: Freigeben & starten", "demo-lead", "start:3")
    seq = chatlog.ChannelLog("demo-lead").append("alert", title="#3 Idee", text="…")["seq"]
    c.post("/api/service/demo-lead/command", json={"text": "park:3", "label": "Parken", "button_seq": seq})
    assert decisions.recent(control)[-1]["text"] == "#3 Idee: Parken"
    # housekeeping taps are no decisions, and agents do not reach the route at all
    for text in ("replaced", "archive:3", "finish:3", "goto:3"):
        c.post("/api/service/demo-lead/command", json={"text": text, "label": "x", "button_seq": seq})
    assert len(decisions.recent(control)) == 2
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    assert c.post("/api/service/demo-lead/command", json={"text": "start:4", "label": "Freigeben"}).status_code == 403
    assert len(decisions.recent(control)) == 2


def test_chat_service_does_not_write_decisions(app_client, monkeypatch):
    """Its container (chat agents) gets decisions.jsonl read-only: the tap
    lands in the transcript there, the decision is the web app's to write."""
    server = pytest.importorskip("agent_team.chat.server")  # needs claude_agent_sdk (chat image)
    monkeypatch.setattr(server, "runtimes", {})
    ev = server.command("demo-lead", server.Command(text="start:3", label="Freigeben & starten", button_seq=9))
    assert ev["type"] == "command" and ev["label"] == "Freigeben & starten"
    assert [e["type"] for e in chatlog.iter_tail("demo-lead")] == ["command", "resolved"]
    assert decisions.recent(projects.get("demo").control_dir) == []


def test_park_and_propose_rules():
    t = db.create_task("x", "d", 2, [])
    assert db.propose_task(t["id"], "why")["proposed_at"]
    parked = db.park_task(t["id"], "Duplikat von #1")
    assert parked["status"] == "backlog" and parked["proposed_at"] is None
    assert parked["lead_note"] == "Duplikat von #1"
    assert db.propose_task(t["id"], "again") is None  # only new / refined


def test_merge_agents_only_their_own_ideas(app_client, monkeypatch):
    mod, c, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    target = db.create_task("Ziel", "a", 2, [])
    user = db.create_task("Meins", "b", 2, [])
    scout = db.create_task("Scout", "c\n\n(Vorschlag des Scouts tests)", 2, [])
    assert c.post(f"/p/demo/api/tasks/{user['id']}/merge", json={"into": target["id"]}).status_code == 403
    r = c.post(f"/p/demo/api/tasks/{scout['id']}/merge", json={"into": target["id"], "note": "Duplikat"})
    assert r.status_code == 200 and "Aus #%d übernommen: Scout" % scout["id"] in r.json()["details"]
    merged = db.get_task(scout["id"])
    assert merged["status"] == "closed" and merged["lead_note"] == f"Zusammengelegt in #{target['id']}: Duplikat"
    # the user's click may merge the user's own task
    monkeypatch.setattr(mod, "_internal_client", lambda r: False)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    assert c.post(f"/p/demo/api/tasks/{user['id']}/merge", json={"into": target["id"]}).status_code == 200


def test_close_agents_only_their_own_ideas(app_client, monkeypatch):
    mod, c, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    user = db.create_task("Meins", "b", 2, [])
    scout = db.create_task("Scout", "c\n\n(Folge-Task von #3, angelegt vom Lead)", 2, [])
    assert c.post(f"/p/demo/api/tasks/{user['id']}/close", json={"reason": "überholt"}).status_code == 403
    r = c.post(f"/p/demo/api/tasks/{scout['id']}/close", json={"reason": "überholt"})
    assert r.status_code == 200 and r.json()["status"] == "closed" and r.json()["lead_note"] == "überholt"
    # closed is its own list, not the active one and not the backlog
    assert scout["id"] not in [t["id"] for t in c.get("/p/demo/api/tasks").json()]
    assert scout["id"] not in [t["id"] for t in c.get("/p/demo/api/tasks?status=backlog").json()]
    assert [t["id"] for t in c.get("/p/demo/api/tasks?status=closed").json()] == [scout["id"]]
    # the user may close their own (no body needed), and reopen
    monkeypatch.setattr(mod, "_internal_client", lambda r: False)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    assert c.post(f"/p/demo/api/tasks/{user['id']}/close").json()["status"] == "closed"
    assert c.post(f"/p/demo/api/tasks/{user['id']}/restore").json()["status"] == "new"


def test_run_lead_now_writes_trigger(app_client, monkeypatch, demo_project):
    mod, c, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    assert c.post("/p/demo/api/scouts/lead/run").status_code == 403  # agents can't
    monkeypatch.setattr(mod, "_internal_client", lambda r: False)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    ids = {s["id"]: s for s in c.get("/p/demo/api/scouts").json()}
    assert all("channel" in s for s in ids.values())   # the chat it reports to gets the button
    assert ids["lead"]["lead"] is True
    assert c.post("/p/demo/api/scouts/nope/run").status_code == 404
    assert c.post("/p/demo/api/scouts/lead/run").json() == {"requested": True}
    assert (demo_project.control_dir / "scouts" / "lead.run").exists()
    assert c.get("/p/demo/api/scouts").json()[[s["id"] for s in c.get("/p/demo/api/scouts").json()].index("lead")]["requested"]


def test_watchdog_dismiss_is_the_users_tap(app_client, monkeypatch, demo_project):
    import json as _json

    from agent_team.chat import log as chatlog
    mod, c, _ = app_client
    wd = projects.Channel(id="demo-watchdog", project="demo", label="Watchdog", cwd="/tmp")
    p = dataclasses.replace(projects.get("demo"), channels=(*projects.get("demo").channels, wd))
    projects.register(p)
    monkeypatch.setattr(projects, "all_projects", lambda: [p])
    log = chatlog.ChannelLog("demo-watchdog")
    a1 = log.append("alert", text="stale", title="Stale")
    a2 = log.append("alert", text="db", title="DB")
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    assert [a["seq"] for a in c.get("/p/demo/api/watchdog").json()] == [a1["seq"], a2["seq"]]
    d = demo_project.control_dir / "watchdog"
    d.mkdir(parents=True)
    (d / "k1.json").write_text(_json.dumps({"alerts": {"demo-watchdog": [a1["seq"]], "other-channel": [1]}}))
    assert c.post("/p/demo/api/watchdog/dismiss/k1").status_code == 403  # agents can't
    monkeypatch.setattr(mod, "_internal_client", lambda r: False)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    assert c.post("/p/demo/api/watchdog/dismiss/k1").json() == {"deleted": 1, "already": 0}
    assert c.post("/p/demo/api/watchdog/dismiss/k1").json() == {"deleted": 0, "already": 1}  # second tap
    assert c.post("/p/demo/api/watchdog/dismiss/nope").status_code == 404
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    assert [a["seq"] for a in c.get("/p/demo/api/watchdog").json()] == [a2["seq"]]


def test_apply_branch_is_the_users_tap(app_client, monkeypatch, demo_project):
    import json as _json

    from agent_team.tasks import mirror
    mod, c, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: False)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    tid = c.post("/p/demo/api/tasks", json={"title": "Idee", "repos": ["demo-swing"]}).json()["id"]
    assert c.get(f"/p/demo/api/tasks/{tid}/changes").json() == {"state": None, "diff": ""}
    assert c.post(f"/p/demo/api/tasks/{tid}/apply").status_code == 409   # ran in the live checkout
    d = demo_project.control_dir / "worktrees"
    d.mkdir(parents=True, exist_ok=True)
    st = {"branch": f"task/{tid}", "pending": True,
          "repos": {"demo-swing": {"base": "main", "ahead": 2, "stat": "1 file changed"}}}
    (d / f"{tid}.json").write_text(_json.dumps(st))
    (d / f"{tid}.diff").write_text("+x = 2\n")
    assert c.get(f"/p/demo/api/tasks/{tid}/changes").json() == {"state": st, "diff": "+x = 2\n"}
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    assert c.post(f"/p/demo/api/tasks/{tid}/apply").status_code == 403   # agents never merge
    monkeypatch.setattr(mod, "_internal_client", lambda r: False)
    assert c.post(f"/p/demo/api/tasks/{tid}/apply").json() == {"requested": True}
    assert (d / f"{tid}.apply").exists()
    with projects.use("demo"):
        card = mirror.done_card(db.get_task(tid), [])
    assert [b["data"] for row in card["buttons"] for b in row] == [f"apply:{tid}", f"archive:{tid}"]
    assert card["buttons"][0][0]["label"] == "In main übernehmen (mergen, ohne Deploy)"
    assert "task/" in card["text"] and "Committen" not in str(card["buttons"])


def test_board_groups_open_and_recent_done(app_client, monkeypatch):
    mod, c, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    new = db.create_task("Idee", "", 2, [])["id"]
    run = db.create_task("Läuft", "", 1, [])["id"]
    old = db.create_task("Alt erledigt", "", 2, [])["id"]
    fresh = db.create_task("Neu erledigt", "", 2, [])["id"]
    parked = db.create_task("Später", "", 3, [])["id"]
    db.park_task(parked, "später")
    with db._connect() as cx:
        cx.execute("UPDATE tasks SET status='done' WHERE id IN (?, ?)", (old, fresh))
        cx.execute("UPDATE tasks SET updated_at='2020-01-01T00:00:00+01:00' WHERE id=?", (old,))
        cx.execute("UPDATE tasks SET status='running', mode='pipeline' WHERE id=?", (run,))
        for seq, role, status in ((1, "implementation-engineer", "done"), (2, "reviewer", "skipped"),
                                  (3, "test-engineer", "running"), (4, "reviewer", "pending")):
            cx.execute("INSERT INTO task_stages (task_id, seq, role, kind, goal, status, created_at, updated_at) "
                       "VALUES (?, ?, ?, 'implement', '', ?, '', '')", (run, seq, role, status))
    r = c.get("/p/demo/api/tasks/board")
    assert r.status_code == 200, r.text
    b = r.json()
    ids = {t["id"]: t for t in b["tasks"]}
    assert set(ids) == {new, run, fresh}  # backlog has its own tab
    st = ids[run]["board"]["stages"]
    assert (st["done"], st["total"]) == (1, 3)
    assert st["current"]["index"] == 2 and st["current"]["status"] == "running" and st["current"]["label"]
    assert ids[new]["board"]["stages"] is None and ids[fresh]["board"]["pending_apply"] is False
    assert b["counts"]["backlog"] == 1 and b["counts"]["done"] == 2
    assert b["lead_channel"] == "demo-lead"


def test_offer_shows_buttons_but_runs_nothing(app_client, monkeypatch):
    mod, c, calls = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)   # an agent calls
    t = db.create_task("Meiner", "vom User", 2, [])["id"]
    # an agent may not close the user's task, but it may offer the button
    r = c.post(f"/p/demo/api/tasks/{t}/offer", json={"text": "überholt", "actions": ["close", "merge"]})
    assert r.status_code == 200, r.text
    _, path, body = calls[-1]
    assert path == "/channels/demo-lead/alert"
    assert [b["data"] for row in body["buttons"] for b in row] == [f"close:{t}"]
    assert body["buttons"][0][0]["label"].startswith("Schließen")
    assert db.get_task(t)["status"] == "new"
    # what the state does not allow is refused, with what is possible
    r = c.post(f"/p/demo/api/tasks/{t}/offer", json={"text": "x", "actions": ["retry"]})
    assert r.status_code == 409 and "start" in r.json()["detail"]
    # only chats of this project
    r = c.post(f"/p/demo/api/tasks/{t}/offer", json={"text": "x", "actions": ["close"], "channel": "fremd"})
    assert r.status_code == 400


def test_actions_endpoint_gives_state_and_ways_out(app_client, monkeypatch):
    mod, c, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    t = db.create_task("x", "d", 2, [])["id"]
    r = c.get(f"/p/demo/api/tasks/{t}/actions")
    assert r.status_code == 200
    b = r.json()
    assert b["task"]["id"] == t and "board" in b["task"] and b["actions"][0]["data"] == f"start:{t}"
    assert c.get("/p/demo/api/tasks/99999/actions").status_code == 404


def test_summary_is_saved_apart_from_the_technical_one(app_client, monkeypatch):
    mod, c, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    t = db.create_task("x", "d", 2, [])["id"]
    r = c.post(f"/p/demo/api/tasks/{t}/summary", json={"text": "Umgesetzt: alles"})
    assert r.status_code == 200 and r.json()["user_summary"] == "Umgesetzt: alles"
    assert not db.get_task(t)["execute_summary"]
    assert c.post("/p/demo/api/tasks/99999/summary", json={"text": "x"}).status_code == 404


def test_role_stats_per_role(app_client, monkeypatch):
    mod, c, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    t = db.create_task("x", "d", 2, [])["id"]
    with db._connect() as cx:
        for seq, role, status, verdict, attempt in ((1, "implementation-engineer", "done", "pass", 1),
                                                    (2, "reviewer", "done", "fail", 1),
                                                    (3, "reviewer", "done", "pass", 2)):
            cx.execute("INSERT INTO task_stages (task_id, seq, role, kind, goal, status, verdict, attempt, cost_usd, "
                       "duration_ms, finished_at, created_at, updated_at) VALUES (?, ?, ?, 'x', '', ?, ?, ?, 0.5, "
                       "120000, '2999-01-01T00:00:00+00:00', '', '')", (t, seq, role, status, verdict, attempt))
    rows = {r["role"]: r for r in c.get("/p/demo/api/tasks/role-stats").json()}
    assert rows["reviewer"]["stages"] == 2 and rows["reviewer"]["pass"] == 1 and rows["reviewer"]["fail"] == 1
    assert rows["reviewer"]["retried"] == 1 and rows["reviewer"]["avg_min"] == 2.0
    assert rows["implementation-engineer"]["cost_usd"] == 0.5


def test_agents_get_409_for_a_restated_task_and_may_override(app_client, monkeypatch):
    mod, c, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    first = c.post("/p/demo/api/tasks", json={"title": "Login einmal mit echtem Konto vom Handy prüfen"}).json()
    r = c.post("/p/demo/api/tasks", json={"title": "Login live mit echtem Konto prüfen"})
    assert r.status_code == 409
    assert r.json()["detail"]["similar"][0]["id"] == first["id"]
    r = c.post("/p/demo/api/tasks", json={"title": "Login live mit echtem Konto prüfen", "allow_similar": True})
    assert r.status_code == 201
    # the user is never asked
    monkeypatch.setattr(mod, "_internal_client", lambda r: False)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    assert c.post("/p/demo/api/tasks", json={"title": "Login mit echtem Konto prüfen"}).status_code == 201


def test_closeout_lists_done_tasks_with_an_open_chat(app_client, monkeypatch):
    from agent_team.chat import log as chatlog
    mod, client, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    ids = {}
    for name in ("open", "archived", "nochat", "running"):
        ids[name] = db.create_task(name, "d", 2, ["demo"])["id"]
    for name in ("open", "archived", "nochat"):
        db.mark_done(ids[name])
    for name in ("open", "archived", "running"):
        chatlog.ChannelLog(projects.task_channel_id("demo", ids[name])).append("assistant", text="x")
    chatlog.set_archived(projects.task_channel_id("demo", ids["archived"]), True)

    rows = client.get("/p/demo/api/tasks/closeout").json()
    assert [r["id"] for r in rows] == [ids["open"]]
    assert rows[0]["channel"] == f"task-demo-{ids['open']}" and rows[0]["open_findings"] == []
    assert rows[0]["state"] == "done" and "waits_for" not in rows[0]


def test_closeout_lists_stopped_tasks_waiting_for_the_user(app_client, monkeypatch):
    from agent_team.chat import log as chatlog
    mod, client, _ = app_client
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    ids = {name: db.create_task(name, "d", 2, ["demo"])["id"]
           for name in ("blocked", "paused", "archived", "nochat", "fresh")}
    with db._connect() as cx:
        for name in ("blocked", "paused", "archived", "nochat"):
            cx.execute("UPDATE tasks SET status='blocked', stop_reason='stopped by user' WHERE id=?", (ids[name],))
        cx.execute("UPDATE tasks SET paused_reason='budget' WHERE id=?", (ids["paused"],))
    for name in ("blocked", "paused", "archived", "fresh"):
        chatlog.ChannelLog(projects.task_channel_id("demo", ids[name])).append("assistant", text="x")
    chatlog.set_archived(projects.task_channel_id("demo", ids["archived"]), True)

    rows = client.get("/p/demo/api/tasks/closeout").json()
    assert [(r["id"], r["state"]) for r in rows] == [(ids["blocked"], "waiting")]
    assert rows[0]["waits_for"] == "blocked: stopped by user"


def test_lead_waiting_entries_and_card():
    from agent_team.worker import lead
    out = lead.parse_lead("""# Lead
```json
{"waiting": [{"id": 5, "note": "Wartet auf deine Freigabe."}, {"id": 6}, {"id": "x", "note": "nein"}],
 "summary": "ok"}
```
""")
    assert out["waiting"] == [{"id": 5, "note": "Wartet auf deine Freigabe.", "answer": None}]
    card = lead.waiting_card({"id": 5, "title": "Titel"}, out["waiting"][0])
    assert card["title"] == "Wartet auf dich: #5 Titel" and card["text"] == "Wartet auf deine Freigabe."
    assert card["buttons"] == [[{"label": "Zum Task – dort klären", "data": "goto:5"}]]
    prompt = lead.build_prompt({"max_proposals": 1}, "Demo", [], [], "", {}, "", "", stopped=[
        {"id": 5, "title": "Titel", "waits_for": "go-ahead for stage 4 (integration)", "last_stage": "Review ok"}])
    assert "#5 Titel" in prompt and "waits for: go-ahead for stage 4 (integration)" in prompt
    assert lead._waiting_key({"id": 5, "updated_at": "a"}) != lead._waiting_key({"id": 5, "updated_at": "b"})


def test_lead_closeout_entries_and_cards():
    from agent_team.worker import lead
    out = lead.parse_lead("""# Lead
```json
{"closeout": [{"id": 1, "note": "Fertig und live."},
              {"id": 2, "note": "Code fertig.", "open": ["Monitoring neu starten", ""]},
              {"id": 3, "note": "Unklar.", "open": ["A"], "discuss": true},
              {"id": "x", "note": "nein"}, {"id": 4}],
 "summary": "ok"}
```
""")
    assert [c["id"] for c in out["closeout"]] == [1, 2, 3]
    assert out["closeout"][1]["open"] == ["Monitoring neu starten"]
    t = {"id": 2, "title": "Titel"}
    clean = lead.closeout_card({"id": 1, "title": "T"}, out["closeout"][0], [])
    assert clean["title"].startswith("Abschließen: #1") and clean["buttons"] == [
        [{"label": "Abschließen – Chat archivieren", "data": "finish:1"}]]
    todo = lead.closeout_card(t, out["closeout"][1], [{"id": 9, "title": "Folge"}])
    assert todo["title"].startswith("Noch offen: #2")
    assert "Monitoring neu starten" in todo["text"] and "#9 Folge" in todo["text"]
    # the agent's "(angelegt)" is dropped; what was not created is said
    claim = dict(out["closeout"][1], open=["Folgeaufgabe: Stückangaben ohne Stückgewicht (angelegt)"])
    card = lead.closeout_card(t, claim, [], ["Stückangaben ohne Stückgewicht"])
    assert "(angelegt)" not in card["text"] and "Folgeaufgabe: Stückangaben ohne Stückgewicht" in card["text"]
    assert "Nicht angelegt (bitte im Task klären): Stückangaben ohne Stückgewicht" in card["text"]
    assert [b["data"] for row in todo["buttons"] for b in row] == ["finish:2", "goto:2"]
    talk = lead.closeout_card({"id": 3, "title": "T"}, out["closeout"][2], [])
    assert [b["data"] for row in talk["buttons"] for b in row] == ["goto:3", "finish:3"]
    prompt = lead.build_prompt({"max_proposals": 1}, "Demo", [], [], "", {}, "", "", closeout=[
        {"id": 2, "title": "Titel", "summary": "Zusammenfassung", "unmerged": True,
         "open_findings": [{"severity": "med", "role": "reviewer", "text": "Rest offen"}]}])
    assert "#2 Titel [branch not merged yet]" in prompt and "Rest offen" in prompt
