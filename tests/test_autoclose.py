"""Lead autopilot: one clean finished task that may be closed, and every single
reason that must keep it the user's decision."""

from __future__ import annotations

import dataclasses
import importlib
import json
import time
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from agent_team import inbox, projects
from agent_team.chat import log as chatlog
from agent_team.chat import web
from agent_team.tasks import autoclose, db, mirror

NOTHING = {"decision": [], "check_later": [], "leftover": []}
BODY = {"did": "Der Export schreibt jetzt Umlaute richtig.", "why": "Live geprüft, nichts übrig.", "open": NOTHING}


def iso(hours_ago: float) -> str:
    return (datetime.now().astimezone() - timedelta(hours=hours_ago)).isoformat(timespec="seconds")


@pytest.fixture()
def env(monkeypatch, tmp_path, demo_project):
    monkeypatch.setenv("AT_ACCESS_TEAM", "example.cloudflareaccess.com")
    monkeypatch.setenv("AT_ACCESS_AUD", "aud")
    import agent_team.app as mod
    mod = importlib.reload(mod)
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(projects, "_task_cache", (-1.0, {}))
    monkeypatch.setattr(mirror, "_post", lambda *a: None)
    lead = projects.Channel(id="demo-lead", project="demo", label="Lead", cwd="/tmp", lead=True)
    p = dataclasses.replace(demo_project, channels=(lead,))
    projects.register(p)
    monkeypatch.setattr(projects, "all_projects", lambda: [p])

    class Env:
        agent = True
        cards: list = []
        fail = False
        client = TestClient(mod.app, headers={"sec-fetch-site": "same-origin"})

        def close(self, tid, **over):
            return self.client.post(f"/p/demo/api/tasks/{tid}/autoclose", json={**BODY, **over})

        def refused(self, tid, **over):
            r = self.close(tid, **over)
            assert r.status_code == 409, r.text
            assert not archived(tid) and not self.cards
            return " | ".join(r.json()["detail"]["refused"])

        def user(self, method, path, body=None):
            self.agent = False
            try:
                return self.client.request(method, path, json=body)
            finally:
                self.agent = True

    e = Env()
    e.cards = []

    async def forward(method, path, body=None):
        if e.fail:
            raise HTTPException(502, "chat service unreachable")
        if path.endswith("/alert"):
            assert path == "/channels/demo-lead/alert"
            # the record comes before the archive marker
            e.cards.append((body, [t["id"] for t in db.list_tasks("done") if archived(t["id"])]))
        return {"seq": len(e.cards)}

    monkeypatch.setattr(web, "_forward", forward)
    monkeypatch.setattr(mod, "_internal_client", lambda r: e.agent)
    monkeypatch.setattr(mod, "access_identity", lambda r: "me@example.com")
    with projects.use(p):
        autoclose.set_on(True)
        yield e


def chan(tid):
    return projects.task_channel_id("demo", tid)


def archived(tid):
    return chatlog.archived(chan(tid))


def say(tid, *events):
    """Write the task chat: (hours ago, type, fields)."""
    d = chatlog.channel_dir(chan(tid))
    d.mkdir(parents=True, exist_ok=True)
    with (d / "log.jsonl").open("a") as f:
        n = len((d / "log.jsonl").read_text().splitlines())
        for i, (ago, kind, extra) in enumerate(events, n + 1):
            f.write(json.dumps({"seq": i, "ts": iso(ago), "type": kind, **extra}) + "\n")


def state(tid, **over):
    d = projects.current().control_dir / "worktrees"
    d.mkdir(parents=True, exist_ok=True)
    st = {"branch": f"task/{tid}", "repos": {"demo-monitoring": {"ahead": 0, "dirty": False}}, "pending": False,
          "applied": ["demo-monitoring → main abc"], "applied_at": iso(6), "deploy_repos": ["demo-monitoring"],
          "deploy_all": ["demo-monitoring"], **over}
    (d / f"{tid}.json").write_text(json.dumps(st))


def sql(q, *args):
    with db._connect() as cx:
        cx.execute(q, args)


def finished(repos=("demo-monitoring",), title="Export repariert"):
    """Done three hours ago, merged, released, summed up, quiet."""
    tid = db.create_task(title, "d", 2, list(repos))["id"]
    sql("UPDATE tasks SET status='done', mode='pipeline', updated_at=? WHERE id=?", iso(3), tid)
    for seq, role in ((1, "implementation-engineer"), (2, "reviewer"), (3, "integration-ops")):
        sql("INSERT INTO task_stages (task_id, seq, role, kind, goal, status, verdict, finished_at, created_at, "
            "updated_at) VALUES (?, ?, ?, 'x', '', 'done', 'pass', ?, '', '')", tid, seq, role, iso(8 - seq * 1.5))
    projects.register_task_channel("demo", tid, title)
    summarized(tid)
    state(tid)
    say(tid, (3, "busy", {"busy": True}), (2.8, "assistant", {"text": "Fertig."}), (2.8, "busy", {"busy": False}))
    return tid


def summarized(tid, at=2.9, **lists):
    sql("UPDATE tasks SET user_summary='Umgesetzt: …', user_summary_open_json=? WHERE id=?",
        json.dumps({**NOTHING, **lists, "at": iso(at)}), tid)


def stage(tid, seq, **fields):
    for k, v in fields.items():
        sql(f"UPDATE task_stages SET {k}=? WHERE task_id=? AND seq=?", v, tid, seq)


# ---- the clean case ---------------------------------------------------------------

def test_closes_and_records(env):
    tid = finished()
    db.create_task("Rest", f"x\n\n(Folge-Task von #{tid}, angelegt vom Lead)", 2, [])
    r = env.close(tid)
    assert r.status_code == 200 and r.json() == {"result": "closed"}, r.text
    assert archived(tid) and db.get_task(tid)["status"] == "done"
    (card, archived_then), = env.cards
    assert archived_then == []   # recorded first, archived after
    assert card["title"] == f"Automatisch abgeschlossen: #{tid} Export repariert"
    for part in (BODY["did"], BODY["why"], "Release-Stufe 3 bestanden", "demo-monitoring → main abc", "Rest (new)"):
        assert part in card["text"]
    assert card["buttons"] == [[{"label": "Wieder öffnen", "data": f"unarchive:{tid}"}]]
    # the record asks nothing of the user: no push, while a card with buttons still does
    assert inbox.alert_important(card) is False
    assert inbox.alert_important({**card, "source": "lead"}) is True
    marker = json.loads((chatlog.channel_dir(chan(tid)) / "archived.json").read_text())
    assert marker["by"] == "autopilot"
    # once is enough
    assert env.close(tid).status_code == 409 and len(env.cards) == 1
    assert [r["event"] for r in autoclose.audit()][-3:] == ["closing", "closed", "refused"]


def test_links_to_other_repos_are_no_unsaved_work(env):
    tid = finished()
    state(tid, repos={"demo-monitoring": {"dirty": True, "unsaved": False}})
    assert env.close(tid).status_code == 200


def test_nothing_to_deploy_needs_no_release(env):
    tid = finished()
    sql("DELETE FROM task_stages WHERE task_id=? AND seq=3", tid)
    state(tid, deploy_all=[])
    assert env.close(tid).status_code == 200
    assert "nichts zu deployen" in env.cards[0][0]["text"]


# ---- every lock on its own ----------------------------------------------------------

LOCKS = {
    "not done": (lambda t: sql("UPDATE tasks SET status='blocked' WHERE id=?", t), "nicht erledigt"),
    "ticked off with a stage left": (lambda t: stage(t, 3, status="pending"), "nicht alle Stufen"),
    "a failed stage": (lambda t: stage(t, 1, status="failed"), "nicht alle Stufen"),
    "review not passed": (lambda t: stage(t, 2, verdict="fail"), "nicht alle Stufen"),
    "no stages": (lambda t: sql("DELETE FROM task_stages WHERE task_id=?", t), "nicht alle Stufen"),
    "branch pending": (lambda t: state(t, pending=True), "noch nicht (ganz) übernommen"),
    "uncommitted files": (lambda t: state(t, repos={"demo-monitoring": {"dirty": True}}), "noch nicht (ganz)"),
    "work left in the folder": (lambda t: state(t, repos={"demo-monitoring": {"dirty": True, "unsaved": True}}),
                                "noch nicht (ganz)"),
    "branch state unknown": (lambda t: (projects.current().control_dir / "worktrees" / f"{t}.json").unlink(),
                             "unbekannt"),
    "branch state broken": (lambda t: state(t, pending=None), "unbekannt"),
    "never merged": (lambda t: state(t, applied=None), "kein Nachweis"),
    "merge time unknown": (lambda t: state(t, applied_at=None), "kein Nachweis"),
    "deploy unknown, no release": (lambda t: (sql("DELETE FROM task_stages WHERE task_id=? AND seq=3", t),
                                              state(t, deploy_all=None)), "keine bestandene Release-Stufe"),
    "release before the merge": (lambda t: state(t, applied_at=iso(1)), "keine bestandene Release-Stufe"),
    "merge tap waiting": (lambda t: (projects.current().control_dir / "worktrees" / f"{t}.apply").write_text("1"),
                          "läuft noch"),
    "paused by the user": (lambda t: sql("UPDATE tasks SET user_paused_at='x' WHERE id=?", t), "pausiert"),
    "live repo": (lambda t: sql("UPDATE tasks SET repos_json='[\"demo-swing\"]' WHERE id=?", t), "Live-Repo"),
    "live repo, short name": (lambda t: sql("UPDATE tasks SET repos_json='[\"swing\"]' WHERE id=?", t), "Live-Repo"),
    "repos unknown": (lambda t: sql("UPDATE tasks SET repos_json='[]' WHERE id=?", t), "Repos unbekannt"),
    "summary without lists": (lambda t: db.set_user_summary(t, "Offen: nichts"), "nicht eindeutig"),
    "summary older than done": (lambda t: summarized(t, at=5), "nicht eindeutig"),
    "a list is missing": (lambda t: sql("UPDATE tasks SET user_summary_open_json=? WHERE id=?", json.dumps(
        {"decision": [], "leftover": [], "at": iso(2.9)}), t), "nicht eindeutig"),
    "only the last apply had nothing to deploy": (lambda t: (sql(
        "DELETE FROM task_stages WHERE task_id=? AND seq=3", t), state(t, deploy_repos=[])), "Release-Stufe"),
    "live repo dropped by a re-plan": (lambda t: state(t, repos={"demo-monitoring": {}, "demo-swing": {}}),
                                       "Live-Repo"),
    "root repo beside live repos": (lambda t: state(t, repos={".": {}, "demo-monitoring": {}}), "Repos unbekannt"),
    "live repo deployed": (lambda t: state(t, deploy_all=["demo-monitoring", "demo-swing"]), "Live-Repo"),
    "open finding in the last review": (lambda t: stage(t, 2, findings_json=json.dumps(
        [{"id": "F1", "severity": "high", "text": "x", "resolved": False}])), "offene Befunde"),
    "open medium finding, as stages store it": (lambda t: stage(t, 2, findings_json=json.dumps(
        [{"id": "F1", "severity": "med", "text": "x", "resolved": False}])), "offene Befunde"),
    "agent woke up later": (lambda t: say(t, (2, "busy", {"busy": True}), (2, "assistant", {"text": "Soll ich?"}),
                                          (2, "busy", {"busy": False})), "ging es nach der Zusammenfassung weiter"),
    "question ran out": (lambda t: say(t, (3, "question", {"req_id": "q", "questions": []}),
                                       (3, "resolved", {"req_id": "q", "outcome": "keine Antwort"})),
                         "ohne deine Antwort abgelaufen"),
    "open question": (lambda t: say(t, (2, "question", {"req_id": "q", "questions": []})), "offene Frage"),
    "agent working": (lambda t: say(t, (2, "busy", {"busy": True})), "arbeitet noch"),
    "background work": (lambda t: say(t, (2, "bg", {"running": 1})), "arbeitet noch"),
    "not quiet yet": (lambda t: say(t, (0.5, "assistant", {"text": "Übrigens"})), "letzten Stunde"),
    "user wrote afterwards": (lambda t: say(t, (2, "user", {"text": "Und?"}), (1.9, "assistant", {"text": "Ja"})),
                              "noch etwas geschrieben"),
    "no chat": (lambda t: (chatlog.channel_dir(chan(t)) / "log.jsonl").unlink(), "kein Task-Chat"),
}


@pytest.mark.parametrize("name", LOCKS)
def test_lock(env, name):
    change, why = LOCKS[name]
    tid = finished()
    change(tid)
    assert why in env.refused(tid)


def test_older_findings_are_the_reviews_business(env):
    tid = finished()
    stage(tid, 1, findings_json=json.dumps([{"id": "F1", "severity": "high", "text": "x", "resolved": False}]))
    stage(tid, 2, findings_json=json.dumps([{"id": "F2", "severity": "low", "text": "x", "resolved": False}]))
    assert env.close(tid).status_code == 200


# What went wrong or was doubtful in the cards before the autopilot existed.
@pytest.mark.parametrize("lists", [
    {"decision": ["42 Preise korrigieren, nur wenn gewünscht"]},
    {"leftover": ["Datenlücke daneben, bei Bedarf eigener Task"]},
    {"check_later": ["ersten Lauf am Dienstag ansehen"]},
    {"check_later": ["einmal im Flugmodus ausprobieren"]},
])
def test_either_account_naming_something_keeps_the_card(env, lists):
    point = next(iter(lists.values()))[0]
    tid = finished()
    assert point in env.refused(tid, open={**NOTHING, **lists})   # the lead
    summarized(tid, **lists)
    assert point in env.refused(tid)                              # the task chat


def follow(tid, title="Rest", status=None):
    t = db.create_task(title, f"x\n\n(Folge-Task von #{tid}, angelegt vom Lead)", 2, [])["id"]
    if status:
        sql("UPDATE tasks SET status=? WHERE id=?", status, t)
    return t


def test_points_with_a_follow_up_do_not_hold_the_task(env):
    tid = finished()
    summarized(tid, leftover=["Datenlücke  im Mai"])          # the task chat's words, other spacing
    stage(tid, 2, findings_json=json.dumps([{"id": "F1", "severity": "med", "text": "x", "resolved": False}]))
    lead = {**NOTHING, "check_later": ["ersten Lauf ansehen"]}
    f = follow(tid)
    claims = [{"point": p, "task": f} for p in ("Datenlücke im Mai", "ersten Lauf ansehen", "Stufe 2 F1")]
    for i in range(3):       # each point counts
        env.refused(tid, open=lead, covered=claims[:i] + claims[i + 1:])
    assert env.close(tid, open=lead, covered=claims).json() == {"result": "closed"}
    text = env.cards[0][0]["text"]
    assert f"ersten Lauf ansehen → #{f} Rest (new)" in text and "jeder offene Punkt hat einen Folge-Task" in text
    assert text.count("Rest (new)") == 3 and "nennen nichts Offenes" not in text


@pytest.mark.parametrize("case", ["decision of the lead", "decision of the chat", "no such task", "itself", "dropped", "finished",
                                  "high finding"])
def test_what_a_follow_up_cannot_cover(env, case):
    tid, lists = finished(), {"leftover": ["Punkt"]}
    f = {"no such task": 9999, "itself": tid}.get(case) or follow(tid, status={"dropped": "closed", "finished": "done"}.get(case))
    point = "Punkt"
    if case.startswith("decision"):
        lists = {"decision": ["Punkt"]}
    if case == "decision of the chat":
        summarized(tid, **lists)
        lists = {}
    if case == "high finding":
        stage(tid, 2, findings_json=json.dumps([{"id": "F1", "severity": "high", "text": "x", "resolved": False}]))
        lists, point = {}, "Stufe 2 F1"
    env.refused(tid, open={**NOTHING, **lists}, covered=[{"point": point, "task": f}])


PROOF = "Alle sieben Dienste laufen seit 01:29 auf dem neuen Image."


def test_points_settled_since_do_not_hold_the_task(env):
    tid = finished()
    summarized(tid, leftover=["Übrige Dienste  neu bauen"])
    env.refused(tid)
    said = [{"point": "Übrige Dienste neu bauen", "proof": PROOF}]
    assert env.close(tid, settled=said).json() == {"result": "closed"}
    text = env.cards[0][0]["text"]
    assert f"Übrige Dienste neu bauen → {PROOF}" in text and "inzwischen erledigt" in text


@pytest.mark.parametrize("lists,point,proof", [
    ({"decision": ["Preis?"]}, "Preis?", PROOF), ({"leftover": ["Punkt"]}, "Punkt", "erledigt"),
    ({"leftover": ["Punkt"]}, "Anderer", PROOF),
    ({"check_later": ["Am 03.01.2099 prüfen"]}, "Am 03.01.2099 prüfen", PROOF)])
def test_what_no_proof_settles(env, lists, point, proof):
    tid = finished()
    summarized(tid, **lists)
    env.refused(tid, settled=[{"point": point, "proof": proof}])


def test_the_lead_must_send_all_lists(env):
    tid = finished()
    assert env.close(tid, open={"decision": [], "check_later": []}).status_code == 422
    assert env.close(tid, why="").status_code == 422
    assert not archived(tid)


def test_at_most_five_per_run(env):
    ids = [finished(title=f"T{i}") for i in range(6)]
    assert [env.close(t).status_code for t in ids] == [200] * 5 + [409]
    assert not archived(ids[-1])
    old = [{**r, "ts": r["ts"] - 3601} for r in autoclose.audit()]
    assert autoclose.cap_reached(autoclose.audit()) and not autoclose.cap_reached(old)


# ---- failures -------------------------------------------------------------------------

def test_no_record_no_close(env):
    tid = finished()
    env.fail = True
    assert env.close(tid).status_code == 502 and not archived(tid)
    assert not autoclose.closed_by_autopilot(tid)
    env.fail = False
    assert env.close(tid).status_code == 200 and archived(tid)   # next run


def test_failed_archive_is_corrected(env, monkeypatch):
    tid = finished()

    def broken(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(chatlog, "set_archived", broken)
    assert env.close(tid).status_code == 500
    assert [c["title"] for c, _ in env.cards][-1] == f"Doch nicht abgeschlossen: #{tid}"
    assert not autoclose.closed_by_autopilot(tid)


def test_a_message_while_the_record_is_posted_keeps_it_open(env, monkeypatch):
    tid = finished()
    plain = web._forward

    async def slow(method, path, body=None):
        out = await plain(method, path, body)
        if body["source"] == "autopilot":
            say(tid, (0, "user", {"text": "Moment!"}))
        return out
    monkeypatch.setattr(web, "_forward", slow)
    assert env.close(tid).status_code == 409 and not archived(tid)
    assert env.cards[-1][0]["title"].startswith("Doch nicht abgeschlossen")


def test_failed_write_leaves_no_archive_marker(env, monkeypatch):
    tid = finished()
    monkeypatch.setattr(chatlog.Path, "write_text", lambda self, *a, **k: open(self, "w").close() or 1 / 0)
    with pytest.raises(ZeroDivisionError):
        chatlog.set_archived(chan(tid), True)
    assert not archived(tid)


# ---- the switch ---------------------------------------------------------------------------

def test_off_by_default_and_when_unreadable(env):
    path = autoclose.root() / "config.json"
    path.unlink()
    assert autoclose.load_config()["on"] is False
    for text in ("{", "[]", '{"on": "yes"}', '{"on": 1}', "null"):
        path.write_text(text)
        assert autoclose.load_config()["on"] is False, text


def test_trial_closes_nothing_and_counts_objections(env):
    autoclose.set_on(False)
    calm, talked = finished(title="A"), finished(title="B")
    for t in (calm, talked, calm):
        assert env.close(t).json() == {"result": "would_close"}
    assert not env.cards and not archived(calm)
    time.sleep(0.01)
    say(calm, (-0.01, "command", {"text": f"archive:{calm}"}))
    say(talked, (-0.01, "user", {"text": "Mach die Korrektur"}))
    trial = autoclose.status()["trial"]
    assert trial == {"cases": 2, "needed": autoclose.TRIAL_CASES, "objections": [talked]}


def test_trial_sees_answers_and_reopening_and_keeps_them(env):
    autoclose.set_on(False)
    answered, reopened = finished(title="A"), finished(title="B")
    for t in (answered, reopened):
        env.close(t)
    time.sleep(0.01)
    say(answered, (-0.01, "resolved", {"req_id": "q", "outcome": "Ja"}))
    env.user("POST", f"/p/demo/api/tasks/{reopened}/reopen")
    assert autoclose.status()["trial"]["objections"] == [answered, reopened]
    (chatlog.channel_dir(chan(answered)) / "log.jsonl").unlink()   # moved on past what is read
    assert autoclose.status()["trial"]["objections"] == [answered, reopened]


def test_only_the_user_reaches_the_switch(env):
    assert env.client.get("/api/lead-autopilot/demo").status_code == 403
    assert env.client.post("/api/lead-autopilot/demo", json={"on": True}).status_code == 403
    r = env.user("POST", "/api/lead-autopilot/demo", {"on": False})
    assert r.status_code == 200 and r.json()["on"] is False
    assert env.user("POST", "/api/lead-autopilot/demo", {"on": "ja"}).status_code == 400
    assert env.user("GET", "/api/lead-autopilot/nope").status_code == 404
    # nor can an agent post something that looks like the record
    assert env.client.post("/p/demo/api/notify/demo-lead",
                           json={"text": "x", "source": "autopilot"}).status_code == 403


@pytest.mark.parametrize("how", ["button", "reopen the work"])
def test_reopening_switches_it_off_for_good_for_that_task(env, how):
    tid, other = finished(title="A"), finished(title="B")
    assert env.close(tid).status_code == 200
    if how == "button":
        r = env.user("POST", f"/api/chat/{chan(tid)}/archive", {"archived": False})
        assert r.json() == {"archived": False, "autopilot_off": True} and not archived(tid)
    else:
        assert env.user("POST", f"/p/demo/api/tasks/{tid}/reopen").status_code == 200
        sql("UPDATE tasks SET status='done', updated_at=? WHERE id=?", iso(3), tid)
        chatlog.set_archived(chan(tid), False)
    cfg = autoclose.load_config()
    assert cfg["on"] is False and f"#{tid}" in cfg["note"] and cfg["reopened"] == [tid]
    assert env.close(other).json() == {"result": "would_close"}
    env.user("POST", "/api/lead-autopilot/demo", {"on": True})
    env.cards.clear()
    assert "wieder geöffnet" in env.refused(tid)
    assert env.close(other).json() == {"result": "closed"}


def test_unarchiving_a_task_the_user_closed_changes_nothing(env):
    tid = finished()
    env.user("POST", f"/api/chat/{chan(tid)}/archive", {"archived": True})
    r = env.user("POST", f"/api/chat/{chan(tid)}/archive", {"archived": False})
    assert r.json()["autopilot_off"] is False and autoclose.load_config()["on"] is True


def test_chat_comes_back_when_the_work_goes_on(env, monkeypatch):
    tid = finished()
    monkeypatch.setattr(projects, "task_channels", lambda: [
        projects.Channel(id=chan(tid), project="demo", label="t", cwd="/tmp", task_id=tid)])
    mirror.tick()
    env.close(tid)
    mirror.tick()
    assert archived(tid)
    db.reopen_task(tid)
    mirror.tick()
    assert not archived(tid)


# ---- summary and list for the lead ------------------------------------------------------------

def test_summary_lists_count_only_for_a_done_task(env):
    tid = finished()
    url = f"/p/demo/api/tasks/{tid}/summary"
    # not the task chat: it is not working right now
    assert env.client.post(url, json={"text": "x", "open": NOTHING}).json()["user_summary_open"] is None
    say(tid, (0, "busy", {"busy": True}))
    assert env.client.post(url, json={"text": "x", "open": NOTHING}).json()["user_summary_open"]["decision"] == []
    assert env.client.post(url, json={"text": "x", "open": {"decision": []}}).status_code == 422
    assert env.client.post(url, json={"text": "x"}).json()["user_summary_open"] is None
    sql("UPDATE tasks SET status='plan_ready' WHERE id=?", tid)
    assert env.client.post(url, json={"text": "x", "open": NOTHING}).json()["user_summary_open"] is None


def test_named_points_stay_until_the_user_wrote(env):
    tid = finished()
    url = f"/p/demo/api/tasks/{tid}/summary"
    say(tid, (0, "busy", {"busy": True}))
    named = {**NOTHING, "decision": ["Preis?"]}
    post = lambda **b: env.client.post(url, json={"text": "x", **b}).json()["user_summary_open"]  # noqa: E731
    assert post(open=named)["decision"] == ["Preis?"]
    assert post(open=NOTHING)["decision"] == ["Preis?"]
    assert post()["decision"] == ["Preis?"]
    say(tid, (0, "user", {"text": "So lassen"}))
    assert post(open=NOTHING)["decision"] == []


def test_summary_prompt_asks_for_the_lists_only_when_done():
    done = {"id": 1, "status": "done"}
    assert '"check_later": []' in mirror.summary_prompt(done, [])
    assert "check_later" not in mirror.summary_prompt({"id": 1, "status": "blocked"}, [])


def test_closeout_says_how_long_the_chat_was_quiet(env):
    tid = finished()
    quiet = lambda: env.client.get("/p/demo/api/tasks/closeout").json()[0]["quiet_s"]  # noqa: E731
    assert 2.7 * 3600 < quiet() < 2.9 * 3600
    say(tid, (2, "bg", {"running": 1}))
    assert quiet() is None
    say(tid, (1.5, "bg", {"running": 0}))
    assert 1.4 * 3600 < quiet() < 1.6 * 3600
    say(tid, (0.1, "busy", {"busy": True}))
    assert quiet() is None


def test_closeout_key_changes_with_the_task(env):
    tid = finished()
    row = lambda: env.client.get("/p/demo/api/tasks/closeout").json()[0]  # noqa: E731
    first = row()
    assert first["key"] == row()["key"] and first["still_open"]["decision"] == []
    follow = db.create_task("Rest", f"(Folge-Task von #{tid}, angelegt vom Lead)", 2, [])["id"]
    assert row()["key"] == first["key"] and row()["follow_ups"][0]["id"] == follow
    db.mark_done(follow)
    second = row()["key"]
    say(tid, (1, "user", {"text": "Hinweis"}))
    assert len({first["key"], second, row()["key"]}) == 3
