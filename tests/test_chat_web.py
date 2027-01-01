"""Chat on the web side: transcript log, open requests, inbox items, notify
routing. (The agent runtime itself needs the SDK and runs in the chat image.)"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from agent_team import inbox, projects
from agent_team.chat import log as chatlog


@pytest.fixture()
def chat_project(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-chat", project="demo", label="Demo", cwd="/tmp")
    p = projects.Project(id="demo", name="Demo", data_dir=tmp_path / "projects" / "demo",
                         team_dir=tmp_path / "teams" / "demo", channels=(ch,), tasks=False)
    projects.register(p)
    monkeypatch.setattr(projects, "all_projects", lambda: [p])
    return p


def test_log_seq_and_open_requests(chat_project):
    lg = chatlog.ChannelLog("demo-chat")
    assert lg.append("user", text="hi")["seq"] == 1
    lg.append("permission", req_id="r1", title="Bash", detail="ls")
    lg.append("question", req_id="r2", questions=[{"question": "A or B?", "options": []}])
    lg.append("resolved", req_id="r1", outcome="einmal erlaubt")
    assert [e["req_id"] for e in chatlog.open_requests("demo-chat")] == ["r2"]
    # a second writer (restart) continues the sequence
    assert chatlog.ChannelLog("demo-chat").append("assistant", text="x")["seq"] == 5
    assert [e["seq"] for e in chatlog.read_events("demo-chat", after=3)] == [4, 5]


def test_inbox_lists_chat_requests_alerts_and_unread_reply(chat_project, monkeypatch):
    lg = chatlog.ChannelLog("demo-chat")
    lg.append("user", text="hi")
    lg.append("assistant", text="answer")
    lg.append("turn_end")
    lg.append("alert", text="disk 95%", title="Watchdog")
    lg.append("permission", req_id="r1", title="Bash", detail="rm -rf build")
    kinds = sorted(i["kind"] for i in inbox.chat_items(chat_project))
    assert kinds == ["alert", "approval", "reply"]
    chatlog.mark_read("demo-chat", 5)
    # read: alert + reply gone, the open approval stays
    assert [i["kind"] for i in inbox.chat_items(chat_project)] == ["approval"]


def test_reply_push_is_quiet_while_channel_open(chat_project, monkeypatch):
    sent = []
    monkeypatch.setattr(inbox, "SEEN_FILE", chat_project.data_dir / "seen.json")
    monkeypatch.setattr(inbox.push, "send_all", lambda *a, **k: sent.append(a))
    inbox.check_and_notify()  # baseline
    lg = chatlog.ChannelLog("demo-chat")
    chatlog.mark_read("demo-chat", 0)  # user has the channel open right now
    lg.append("assistant", text="done")
    inbox.check_and_notify()
    assert sent == []
    lg.append("alert", text="boom", title="Watchdog")  # alerts always push
    inbox.check_and_notify()
    assert len(sent) == 1 and "Watchdog" in sent[0][0]


def test_notify_route_checks_project_and_forwards(chat_project, monkeypatch):
    import agent_team.app as mod
    from agent_team.chat import web

    calls = []

    async def fake_forward(method, path, body=None):
        calls.append((method, path, body))
        return {"seq": 1}

    monkeypatch.setattr(web, "_forward", fake_forward)
    monkeypatch.setattr(mod, "_internal_client", lambda r: True)
    c = TestClient(mod.app)
    assert c.post("/p/demo/api/notify/demo-chat", json={"text": "disk full", "title": "Watchdog"}).status_code == 200
    assert calls == [("POST", "/channels/demo-chat/alert", {"text": "disk full", "title": "Watchdog", "source": None})]
    assert c.post("/p/other/api/notify/demo-chat", json={"text": "x"}).status_code == 404
    assert c.post("/p/demo/api/notify/demo-chat", json={"text": " "}).status_code == 400


def test_channels_config_parsing(tmp_path, monkeypatch):
    cfg = tmp_path / "projects.yaml"
    cfg.write_text("""
projects:
  xx:
    name: X
    tasks: false
    chat:
      context_file: /ctx.md
      defaults: {backend: claude, claude_model: opus}
      channels:
        - {id: x-main, cwd: /w/x}
        - {id: x-sub, cwd: /w/x/sub, backend: codex, label: Sub}
  yy:
    chat: {enabled: false, channels: [{id: y-main, cwd: /w/y}]}
""")
    reg = projects.load(cfg)
    chans = reg["xx"].channels
    assert [c.id for c in chans] == ["x-main", "x-sub"]
    assert chans[0].context_file == "/ctx.md" and chans[0].claude_model == "opus"
    assert chans[1].backend == "codex" and chans[1].label == "Sub"
    assert reg["yy"].channels == () and reg["xx"].tasks is False


def test_notify_network_reaches_notify_only(chat_project, monkeypatch):
    import agent_team.app as mod
    from agent_team.chat import web

    async def fake_forward(method, path, body=None):
        return {"seq": 1}

    monkeypatch.setattr(web, "_forward", fake_forward)
    monkeypatch.setattr(mod, "_notify_client", lambda r: True)
    c = TestClient(mod.app)
    assert c.post("/p/demo/api/notify/demo-chat", json={"text": "x"}).status_code == 200
    assert c.get("/p/demo/api/tasks").status_code == 403          # no tasks API
    assert c.post("/p/demo/api/tasks", json={"title": "t"}).status_code == 403
    assert c.get("/api/inbox").status_code == 403


def test_delete_hides_messages_but_not_open_requests(chat_project):
    lg = chatlog.ChannelLog("demo-chat")
    lg.append("alert", text="disk 95%", title="Watchdog")          # 1
    lg.append("alert", text="cpu high", title="Monitoring")        # 2
    lg.append("assistant", text="hi")                               # 3
    lg.append("permission", req_id="r1", title="Bash", detail="x")  # 4
    assert chatlog.delete("demo-chat", [3, 4]) == [3]              # open request stays
    assert [e["seq"] for e in chatlog.read_events("demo-chat")] == [1, 2, 4]
    assert chatlog.delete("demo-chat", all_alerts=True) == [1, 2]
    assert [e["seq"] for e in chatlog.read_events("demo-chat")] == [4]
    # deleted alerts leave the inbox; the open approval does not
    assert [i["kind"] for i in inbox.chat_items(chat_project)] == ["approval"]
    # new events after a delete are visible
    lg.append("alert", text="new", title="Watchdog")
    assert [e["seq"] for e in chatlog.read_events("demo-chat", after=4)] == [5]


def test_delete_resolved_requests(chat_project):
    lg = chatlog.ChannelLog("demo-chat")
    lg.append("permission", req_id="r1", title="Bash", detail="x")  # 1
    lg.append("question", req_id="r2", questions=[])                # 2
    lg.append("resolved", req_id="r1", outcome="einmal erlaubt")    # 3
    assert chatlog.delete("demo-chat", [1, 2]) == [1]               # r2 still open
    assert chatlog.delete("demo-chat", [1]) == [1]                  # already hidden: still reported
    lg.append("resolved", req_id="r2", outcome="Birne")             # 4
    assert chatlog.delete("demo-chat", [2]) == [2]


def test_delete_everything_keeps_open_requests(chat_project):
    lg = chatlog.ChannelLog("demo-chat")
    lg.append("user", text="hi")                                    # 1
    lg.append("tool_use", text="Bash(ls)")                          # 2
    lg.append("bg", text="bg task done")                            # 3
    lg.append("permission", req_id="r1", title="Bash", detail="x")  # 4
    assert chatlog.delete("demo-chat", everything=True) == [1, 2, 3]
    assert [e["seq"] for e in chatlog.read_events("demo-chat")] == [4]
    assert chatlog.delete("demo-chat", everything=True) == []       # nothing new


def test_delete_endpoint(chat_project, monkeypatch):
    import agent_team.app as mod
    monkeypatch.setattr(mod, "_jwks", object())
    monkeypatch.setattr(mod, "access_identity", lambda r: "me")
    lg = chatlog.ChannelLog("demo-chat")
    lg.append("alert", text="a")
    c = TestClient(mod.app)
    r = c.post("/api/chat/demo-chat/delete", json={"seqs": [1]})
    assert r.status_code == 200 and r.json() == {"deleted": [1]}
    assert c.post("/api/chat/demo-chat/delete", json={"seqs": ["x"]}).status_code == 400


def test_stream_skips_deleted_and_resumes_from_last_event_id(chat_project):
    import asyncio

    from agent_team.chat import web

    lg = chatlog.ChannelLog("demo-chat")
    for t in ("a", "b", "c"):
        lg.append("assistant", text=t)                              # 1..3
    chatlog.delete("demo-chat", [2])

    class Req:  # disconnects after one poll round
        def __init__(self, headers):
            self.headers, self.n = headers, 0

        async def is_disconnected(self):
            self.n += 1
            return self.n > 1

    async def collect(headers):
        resp = await web.stream("demo-chat", Req(headers), after=0)
        return b"".join([c async for c in resp.body_iterator]).decode()

    out = asyncio.run(collect({}))
    assert "id: 1\n" in out and "id: 2\n" not in out and "id: 3\n" in out
    out = asyncio.run(collect({"last-event-id": "1"}))              # reconnect
    assert "id: 1\n" not in out and "id: 3\n" in out


def test_archive_endpoint(chat_project, monkeypatch):
    import agent_team.app as mod
    from agent_team.chat import web
    monkeypatch.setattr(mod, "_jwks", object())
    monkeypatch.setattr(mod, "access_identity", lambda r: "me")
    c = TestClient(mod.app)
    assert c.post("/api/chat/demo-chat/archive", json={"archived": True}).json()["archived"] is True
    assert web.channel_summary(projects.get_channel("demo-chat"))["archived"] is True
    c.post("/api/chat/demo-chat/archive", json={"archived": False})
    assert chatlog.archived("demo-chat") is False


def test_check_opens_check_chat_once(chat_project, monkeypatch):
    import agent_team.app as mod
    from agent_team.chat import web
    monkeypatch.setattr(mod, "_jwks", object())
    monkeypatch.setattr(mod, "access_identity", lambda r: "me")
    calls = []

    async def fake_forward(method, path, body=None):
        calls.append((method, path, body))
        chatlog.ChannelLog(path.split("/")[2]).append("user", text=body["text"])
        return {}

    monkeypatch.setattr(web, "_forward", fake_forward)
    lg = chatlog.ChannelLog("demo-chat")
    lg.append("assistant", text="hi")                                   # 1
    lg.append("alert", title="Disk voll", text="95 %", source="watchdog")  # 2
    c = TestClient(mod.app)
    assert c.post("/api/chat/demo-chat/check", json={"seq": 1}).status_code == 404  # not an alert
    r = c.post("/api/chat/demo-chat/check", json={"seq": 2})
    assert r.status_code == 200 and r.json() == {"channel": "check-demo-chat-2"}
    ch = projects.get_channel("check-demo-chat-2")
    assert ch.check_of == "demo-chat:2" and ch.project == "demo" and ch.cwd == "/tmp"
    assert len(calls) == 1 and "Disk voll" in calls[0][2]["text"] and "**Löschen**" in calls[0][2]["text"]
    assert c.post("/api/chat/demo-chat/check", json={"seq": 2}).json() == {"channel": "check-demo-chat-2"}
    assert len(calls) == 1  # second tap reopens, no second briefing
    assert web.channel_summary(ch)["check_of"] == "demo-chat:2"


def test_custom_chat_in_a_repo(chat_project, monkeypatch, tmp_path):
    import agent_team.app as mod
    from agent_team.chat import web
    (chat_project.team_dir).mkdir(parents=True)
    (chat_project.team_dir / "team.yaml").write_text("repos: [demo-app]\n")
    monkeypatch.setattr(projects, "_custom_cache", (-1.0, {}))
    monkeypatch.setattr(mod, "_jwks", object())
    monkeypatch.setattr(mod, "access_identity", lambda r: "me")
    sent = []

    async def fake_forward(method, path, body=None):
        sent.append((path, body))
        return {}
    monkeypatch.setattr(web, "_forward", fake_forward)
    c = TestClient(mod.app)
    assert c.get("/api/chat/new-options").json() == [{"project": "demo", "name": "Demo", "root": "tmp",
                                                      "repos": ["demo-app"]}]
    assert c.post("/api/chat/custom", json={"project": "demo", "repo": "nope", "title": "x"}).status_code == 400
    r = c.post("/api/chat/custom", json={"project": "demo", "repo": "demo-app", "title": "Umbau Swing",
                                         "message": "Los geht's"}).json()
    ch = projects.get_channel(r["id"])
    assert ch.custom and ch.cwd == "/tmp/demo-app" and ch.label == "Umbau Swing" and r["custom"] is True
    assert sent == [(f"/channels/{ch.id}/message", {"text": "Los geht's"})]
    # replies of own chats reach the inbox like configured channels (the chat
    # service logs the user's message, the fake forward above does not)
    chatlog.ChannelLog(ch.id).append("user", text="Los geht's")
    chatlog.ChannelLog(ch.id).append("assistant", text="Antwort")
    assert any(i["channel"] == ch.id for i in inbox.chat_items(chat_project))


def test_idea_from_link_goes_to_the_lead(chat_project, monkeypatch):
    import dataclasses

    import agent_team.app as mod
    from agent_team.chat import web
    monkeypatch.setattr(mod, "_jwks", object())
    monkeypatch.setattr(mod, "access_identity", lambda r: "me")
    calls = []

    async def fake_forward(method, path, body=None):
        calls.append((method, path, body))
        return {"started": True}

    monkeypatch.setattr(web, "_forward", fake_forward)
    c = TestClient(mod.app)
    body = {"project": "demo", "link": "https://x.com/a/status/1", "text": "Paper!", "note": "für weekly?"}
    assert c.post("/api/chat/idea", json=body).status_code == 400            # no lead channel yet
    lead = projects.Channel(id="demo-lead", project="demo", label="Lead", cwd="/tmp", lead=True)
    p = dataclasses.replace(chat_project, channels=(*chat_project.channels, lead))
    projects.register(p)
    monkeypatch.setattr(projects, "all_projects", lambda: [p])
    assert c.post("/api/chat/idea", json={**body, "link": "ftp://x"}).status_code == 400
    r = c.post("/api/chat/idea", json=body)
    assert r.status_code == 200 and r.json() == {"channel": "demo-lead"}
    method, path, sent = calls[-1]
    assert path == "/channels/demo-lead/message"
    assert "https://x.com/a/status/1" in sent["text"] and "Paper!" in sent["text"] and "für weekly?" in sent["text"]
    assert "api.fxtwitter.com" in sent["text"] and "NICHT vorschlagen/starten" in sent["text"]


def test_inbox_takes_only_what_needs_the_user(chat_project):
    lg = chatlog.ChannelLog("demo-chat")
    lg.append("alert", text="nichts gefunden", title="Lauf fertig (po)", level="info")
    lg.append("alert", text="x", title="Errors in container logs: api", level="info")
    for t in ("10:01", "10:11", "10:21"):
        lg.append("alert", text="DB-Fehler", title=f"Watchdog {t}–{t}")       # no level = important
    lg.append("alert", text="bitte entscheiden", title="Vorschlag", level="info",
              buttons=[[{"label": "Ja", "data": "yes"}]])                     # a card wants a tap
    lg.append("system", text="Lead erklärt …")
    lg.append("assistant", text="automatische Erklärung")                     # not asked for
    items = inbox.chat_items(chat_project)
    alerts = [i for i in items if i["kind"] == "alert"]
    assert sorted(i["reason"].split(" (")[0] for i in alerts) == ["Vorschlag", "Watchdog 10:21–10:21"]
    grouped = next(i for i in alerts if i["reason"].startswith("Watchdog"))
    assert grouped["count"] == 3 and len(grouped["seqs"]) == 3 and "3×" in grouped["reason"]
    assert not any(i["kind"] == "reply" for i in items)
    lg.append("user", text="Und jetzt?")
    lg.append("assistant", text="Antwort an dich")
    assert any(i["kind"] == "reply" for i in inbox.chat_items(chat_project))
    # per channel: all = everything, none = only open questions/approvals
    inbox.set_channel_mode("demo-chat", "all")
    assert len([i for i in inbox.chat_items(chat_project) if i["kind"] == "alert"]) == 4
    inbox.set_channel_mode("demo-chat", "none")
    assert inbox.chat_items(chat_project) == []
    inbox.set_channel_mode("demo-chat", "important")
    assert inbox.channel_modes() == {}


def test_inbox_takeover_request(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    monkeypatch.setenv("AT_BROWSER_VIEWS", '{"demo": "http://browser-demo:6080"}')
    ch = projects.Channel(id="demo-mkt", project="demo", label="Marketing", cwd="/tmp",
                          browser_mcp="http://browser-demo:8931/mcp")
    p = projects.Project(id="demo", name="Demo", data_dir=tmp_path / "projects" / "demo",
                         team_dir=tmp_path / "teams" / "demo", channels=(ch,), tasks=False)
    lg = chatlog.ChannelLog("demo-mkt")
    lg.append("user", text="Melde dich bei dem Forum an")
    lg.append("assistant", text="Bitte übernimm den Browser: Login auf forum.example.invalid")
    item = next(i for i in inbox.chat_items(p) if i["channel"] == "demo-mkt")
    assert item["kind"] == "takeover" and item["browser"].startswith("/browser/demo/vnc.html")
    lg.append("user", text="fertig")
    lg.append("assistant", text="Danke, ich bin drin.")
    item = next(i for i in inbox.chat_items(p) if i["channel"] == "demo-mkt")
    assert item["kind"] == "reply" and "browser" not in item


def test_check_works_in_an_own_chat(chat_project, monkeypatch):
    """"Prüfen" on an alert of an own chat (c-…) used to fail with 500:
    check chats only looked up configured and task channels."""
    import agent_team.app as mod
    from agent_team.chat import web
    monkeypatch.setattr(mod, "_jwks", object())
    monkeypatch.setattr(mod, "access_identity", lambda r: "me")
    monkeypatch.setattr(projects, "_custom_cache", (-1.0, {}))
    monkeypatch.setattr(projects, "_check_cache", (-1.0, {}))

    async def fake_forward(method, path, body=None):
        return {}

    monkeypatch.setattr(web, "_forward", fake_forward)
    own = projects.register_custom_channel("demo", "", "Forschung")
    chatlog.ChannelLog(own.id).append("alert", title="Autopilot wartet auf dich", text="Proxy hängt")  # 1
    r = TestClient(mod.app).post(f"/api/chat/{own.id}/check", json={"seq": 1})
    assert r.status_code == 200, r.text
    ch = projects.get_channel(r.json()["channel"])
    assert ch.check_of == f"{own.id}:1" and ch.project == "demo"


# ---------------------------------------------------------------------------
# Container usage + pause
# ---------------------------------------------------------------------------

def _rows():
    mine = {"at.project": "demo", "at.chat": "demo-chat"}
    service = {**mine, "com.docker.compose.oneoff": "False"}
    return [
        {"name": "mine", "status": "running", "labels": mine, "cpu_pct": 150.0, "mem_mb": 100.0,
         "mem_limit_mb": 1000.0, "started_at": "t"},
        {"name": "other-chat", "status": "running", "labels": {"at.project": "demo", "at.chat": "x"},
         "cpu_pct": 50.0, "mem_mb": 5.0},
        {"name": "compose", "status": "running", "labels": service, "cpu_pct": 10.0, "mem_mb": 1.0},
    ]


@pytest.fixture()
def web_client(chat_project, monkeypatch):
    import agent_team.app as mod
    monkeypatch.setattr(mod, "_jwks", object())
    monkeypatch.setattr(mod, "access_identity", lambda r: "me")
    return TestClient(mod.app, headers={"sec-fetch-site": "same-origin"})


def test_containers_view_owned_only(web_client, monkeypatch):
    from agent_team.chat import web
    from agent_team.system import docker_metrics

    async def fake_containers():
        return _rows()

    async def fake_forward(method, path, body=None):
        return {"live": {"containers_paused": {"at": 12.5}}}

    monkeypatch.setattr(docker_metrics, "containers", fake_containers)
    monkeypatch.setattr(web, "_forward", fake_forward)
    r = web_client.get("/api/chat/demo-chat/containers")
    assert r.status_code == 200
    j = r.json()
    assert j["available"] is True and j["paused_at"] == 12.5
    assert j["count"] == 1 and [c["name"] for c in j["containers"]] == ["mine"]
    assert j["cpu_cores"] == 1.5 and j["mem_limit_mb"] == 1000.0


def test_containers_view_survives_unreachable_chat_service(web_client, monkeypatch):
    from fastapi import HTTPException
    from agent_team.chat import web
    from agent_team.system import docker_metrics

    async def fake_containers():
        return _rows()

    async def broken(method, path, body=None):
        raise HTTPException(502, "down")

    monkeypatch.setattr(docker_metrics, "containers", fake_containers)
    monkeypatch.setattr(web, "_forward", broken)
    j = web_client.get("/api/chat/demo-chat/containers").json()
    assert j["available"] is True and j["paused_at"] is None and j["count"] == 1


@pytest.mark.parametrize("exc", ["notconfigured", "http"])
def test_containers_view_unavailable(web_client, monkeypatch, exc):
    import httpx
    from agent_team.chat import web
    from agent_team.system import docker_metrics, docker_ro

    async def boom():
        raise docker_ro.NotConfigured("x") if exc == "notconfigured" else httpx.ConnectError("x")

    async def fake_forward(method, path, body=None):
        return {"live": {"containers_paused": None}}

    monkeypatch.setattr(docker_metrics, "containers", boom)
    monkeypatch.setattr(web, "_forward", fake_forward)
    r = web_client.get("/api/chat/demo-chat/containers")
    assert r.status_code == 200 and r.json() == {"available": False, "paused_at": None}


def test_containers_view_unavailable_keeps_held_pause(web_client, monkeypatch):
    from agent_team.chat import web
    from agent_team.system import docker_metrics, docker_ro

    async def boom():
        raise docker_ro.NotConfigured("x")

    async def fake_forward(method, path, body=None):
        return {"live": {"containers_paused": {"at": 7.0}}}

    monkeypatch.setattr(docker_metrics, "containers", boom)
    monkeypatch.setattr(web, "_forward", fake_forward)
    assert web_client.get("/api/chat/demo-chat/containers").json() == {"available": False, "paused_at": 7.0}


def test_pause_route_beats_generic_catch_all(web_client, monkeypatch):
    from agent_team.chat import web
    calls = []

    async def fake_forward(method, path, body=None):
        calls.append((method, path))
        return {"done": ["a"], "skipped": [], "paused": {"at": 1.0}}

    monkeypatch.setattr(web, "_forward", fake_forward)
    r = web_client.post("/api/chat/demo-chat/containers/pause")
    assert r.status_code == 200 and r.json()["done"] == ["a"]
    assert calls == [("POST", "/channels/demo-chat/containers/pause")]
    assert web_client.post("/api/chat/demo-chat/containers/explode").status_code == 404
    assert len(calls) == 1


@pytest.fixture()
def task_project(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    lead = projects.Channel(id="demo-lead", project="demo", label="Lead", cwd="/tmp", lead=True)
    p = projects.Project(id="demo", name="Demo", data_dir=tmp_path / "projects" / "demo",
                         team_dir=tmp_path / "teams" / "demo", channels=(lead,), tasks=True)
    projects.register(p)
    monkeypatch.setattr(projects, "all_projects", lambda: [p])
    return p


def test_pause_task_chat_sets_user_paused(web_client, task_project, monkeypatch):
    from agent_team.chat import web
    from agent_team.tasks import db as tasks_db
    tasks_db._ensured.clear()
    with projects.use(task_project):
        t = tasks_db.create_task("t", "", 2, [])
    ch = projects.register_task_channel("demo", t["id"], "t")
    calls = []

    async def fake_forward(method, path, body=None):
        calls.append(path)
        return {"done": [], "skipped": [], "paused": None}

    monkeypatch.setattr(web, "_forward", fake_forward)
    assert web_client.post(f"/api/chat/{ch.id}/containers/pause").status_code == 200
    with projects.use(task_project):
        assert tasks_db.get_task(t["id"])["user_paused_at"]
    assert web_client.post(f"/api/chat/{ch.id}/containers/resume").status_code == 200
    with projects.use(task_project):
        assert not tasks_db.get_task(t["id"])["user_paused_at"]
    assert len(calls) == 2


def test_task_containers_view_includes_stage_containers(web_client, task_project, monkeypatch):
    from agent_team.chat import web
    from agent_team.system import docker_metrics
    from agent_team.tasks import db as tasks_db
    tasks_db._ensured.clear()
    with projects.use(task_project):
        t = tasks_db.create_task("t", "", 2, [])
    tid = t["id"]
    cid = projects.task_channel_id("demo", tid)
    rows = [
        {"name": "stage", "status": "running", "labels": {"at.project": "demo", "at.task": str(tid)},
         "cpu_pct": 100.0, "mem_mb": 10.0},
        {"name": "chat", "status": "paused", "labels": {"at.project": "demo", "at.chat": cid},
         "cpu_pct": 0.0, "mem_mb": 5.0},
        {"name": "foreign", "status": "running", "labels": {"at.project": "demo", "at.task": "999"}},
    ]

    async def fake_containers():
        return rows

    async def fake_forward(method, path, body=None):
        return {"live": {"containers_paused": None}}

    monkeypatch.setattr(docker_metrics, "containers", fake_containers)
    monkeypatch.setattr(web, "_forward", fake_forward)
    r = web_client.get(f"/p/demo/api/tasks/{tid}/containers")
    assert r.status_code == 200
    j = r.json()
    assert sorted(c["name"] for c in j["containers"]) == ["chat", "stage"]
    assert j["running"] == 1 and j["paused"] == 1 and j["user_paused_at"] is None

    async def fwd(method, path, body=None):
        assert path == f"/channels/{cid}/containers/pause"
        return {"done": ["stage"], "skipped": [], "paused": {"at": 3.0}}
    monkeypatch.setattr(web, "_forward", fwd)
    assert web_client.post(f"/p/demo/api/tasks/{tid}/containers/pause").status_code == 200
    with projects.use(task_project):
        assert tasks_db.get_task(tid)["user_paused_at"]
    assert projects.get_channel(cid).task_id == tid  # chat registered on demand


def test_task_views_show_user_pause_even_without_docker(web_client, task_project, monkeypatch):
    from agent_team.chat import web
    from agent_team.system import docker_metrics, docker_ro
    from agent_team.tasks import db as tasks_db
    tasks_db._ensured.clear()
    with projects.use(task_project):
        t = tasks_db.create_task("t", "", 2, [])
        tasks_db.set_user_paused(t["id"], True)
    ch = projects.register_task_channel("demo", t["id"], "t")

    async def fake_containers():
        return []

    async def fake_forward(method, path, body=None):
        return {"live": {"containers_paused": None}}

    monkeypatch.setattr(docker_metrics, "containers", fake_containers)
    monkeypatch.setattr(web, "_forward", fake_forward)
    j = web_client.get(f"/api/chat/{ch.id}/containers").json()  # task chat header
    assert j["available"] is True and j["user_paused_at"]

    async def boom():
        raise docker_ro.NotConfigured("x")

    monkeypatch.setattr(docker_metrics, "containers", boom)
    j = web_client.get(f"/p/demo/api/tasks/{t['id']}/containers").json()
    assert j["available"] is False and j["user_paused_at"] and "paused_at" in j
    j = web_client.get(f"/api/chat/{ch.id}/containers").json()
    assert j["available"] is False and j["user_paused_at"]


def test_plain_chat_view_has_no_user_pause_key(web_client, monkeypatch):
    from agent_team.chat import web
    from agent_team.system import docker_metrics

    async def fake_containers():
        return []

    async def fake_forward(method, path, body=None):
        return {"live": {"containers_paused": None}}

    monkeypatch.setattr(docker_metrics, "containers", fake_containers)
    monkeypatch.setattr(web, "_forward", fake_forward)
    assert "user_paused_at" not in web_client.get("/api/chat/demo-chat/containers").json()
