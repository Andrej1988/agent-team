"""Lead autopilot: it rolls out what waits for nothing else, and every single
reason that must keep the release the user's click."""

from __future__ import annotations

import dataclasses
import json
import time

import pytest

from agent_team import projects, triggers
from agent_team.tasks import agent_roles, autoclose, autorelease, click_rules, db, mirror, stage_result
from agent_team.tasks import sql_reads
from test_autoclose import chan, env, iso, say, sql, state  # noqa: F401

REPO = "demo-monitoring"
CODE = "diff --git a/src/export.py b/src/export.py\n--- a/src/export.py\n+++ b/src/export.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n"
OK = {"at": "x", "repos": {REPO: {"ok": True}, ".": {"skipped": "keine"}}}


def allow(on=True, repos=frozenset(), monkeypatch=None):
    p = dataclasses.replace(projects.current(), autopilot_release=on, autopilot_allow=("live_data",))
    projects.register(p)
    roles = dataclasses.replace(agent_roles.current(), LIVE_BOT_REPOS=frozenset(repos))
    monkeypatch.setattr(agent_roles, "current", lambda: roles)
    return p


def no_rules(monkeypatch, tmp_path):
    monkeypatch.setattr(projects, "CONFIG_FILE", tmp_path / "projects.yaml")
    (tmp_path / "click-rules.yaml").write_text(f"{projects.current().id}: {{rules: []}}")


@pytest.fixture()
def on(env, monkeypatch, tmp_path):  # noqa: F811
    env.posts, env.chat_up = [], True
    no_rules(monkeypatch, tmp_path)
    monkeypatch.setattr(mirror, "_post", lambda ch, path, body: env.chat_up and (env.posts.append(body) or True))
    with projects.use(allow(monkeypatch=monkeypatch)):
        assert autoclose.set_release(True)
        yield env


def diff(tid, text=CODE, repo=REPO):
    d = projects.current().control_dir / "worktrees"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{tid}.diff").write_text(f"##### {repo} (main...task/{tid})\n a | 2 +-\n\n{text}")


def ready(title="Export repariert", touches=("live_data",), **branch):
    """Reviewed two hours ago, waits only for its release."""
    tid = db.create_task(title, "d", 2, [REPO])["id"]
    plan = {"touches": list(touches) if touches is not None else None, "max_rounds": 3}
    sql("UPDATE tasks SET status='plan_ready', mode='pipeline', self_started=1, plan_json=?, updated_at=? WHERE id=?",
        json.dumps(plan), iso(2), tid)
    for seq, role in ((1, "implementation-engineer"), (2, "reviewer"), (3, "integration-ops")):
        sql("INSERT INTO task_stages (task_id, seq, role, kind, goal, status, verdict, finished_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'x', ?, ?, ?, '', '')", tid, seq, role, "advise" if seq == 2 else "implement",
            *(("pending", None, None) if seq == 3 else ("done", "pass", iso(4 - seq))))
    projects.register_task_channel("demo", tid, title)
    say(tid, (2, "busy", {"busy": True}), (1.9, "busy", {"busy": False}))
    state(tid, **{"repos": {REPO: {"ahead": 1, "unsaved": False, "new_hosts": []}, ".": {"ahead": 0}}, "pending": True, "applied": None,
                  "suites_evidence": OK, **branch})
    diff(tid)
    return tid


def why(tid):
    return " | ".join(autorelease.refusals(db.get_task(tid), db.list_stages(tid)))


def end(tid, verdict="pass", ok=True, text="Alle Dienste laufen."):
    out = "# Stage result\n```json\n" + json.dumps({"verdict": verdict, "summary": "ausgerollt"}) + "\n```"
    return db.complete_stage(tid, 3, db.list_stages(tid)[2]["attempt"], out, {"release": {"ok": ok, "text": text}})


def test_rolls_out_and_reports(on):
    tid = ready()
    assert why(tid) == "" and autorelease.tick() == tid
    s = db.list_stages(tid)[2]
    assert (s["status"], s["released_by"], s["attempt"]) == ("running", "autopilot", 1)
    assert on.posts[0]["title"].startswith(f"Rollt selbst aus: #{tid}") and autorelease.running(tid)
    assert autorelease.tick() is None and len(on.posts) == 1
    assert end(tid)["status"] == "done"
    autorelease.tick()
    assert on.posts[1]["title"].startswith(f"Selbst ausgerollt: #{tid}") and not autorelease.running(tid)
    assert autoclose.load_config()["release"] and len(on.posts) == 2


def test_one_at_a_time_and_a_daily_limit(on, monkeypatch):
    a, b = ready(), ready("Suche leer")
    first = autorelease.tick()
    assert first in (a, b) and autorelease.tick() is None
    assert f"#{first}" in autoclose.status()["release"]["hold"]
    end(first)
    assert autorelease.tick() == ({a, b} - {first}).pop()
    end(({a, b} - {first}).pop())
    c = ready("Karte verschoben")
    object.__setattr__(projects.current(), "autopilot_max_per_day", 2)
    assert autorelease.tick() is None and "schon 2" in autoclose.status()["release"]["hold"]
    assert db.get_task(c)["status"] == "plan_ready"


def test_a_release_with_a_question_holds_up_only_its_own_repos(on, monkeypatch):
    roles = dataclasses.replace(agent_roles.current(), KNOWN_REPOS=("demo-monitoring", "demo-swing", "demo-core"))
    monkeypatch.setattr(agent_roles, "current", lambda: roles)
    asks = ready()
    autorelease.tick()
    question = '# Stage result\n```json\n{"verdict": "needs_input", "summary": "x", "questions": ["Neu starten?"], "options": ["Ja"]}\n```'
    db.complete_stage(asks, 3, 1, question, {"release": {"ok": True, "text": ""}})
    assert db.list_stages(asks)[2]["status"] == "awaiting_input"
    text = mirror.question_text(db.get_task(asks), db.list_stages(asks)[2])
    assert f"startet der Autopilot keinen anderen Rollout in {REPO}" in text
    same, other = ready("Suche leer"), ready("Karte verschoben", repos={"demo-swing": {"ahead": 1, "unsaved": False, "new_hosts": []}},
                                             suites_evidence={"at": "x", "repos": {"demo-swing": {"ok": True}}})
    sql("UPDATE tasks SET repos_json=? WHERE id=?", json.dumps(["demo-swing"]), other)
    diff(other, repo="demo-swing")
    assert why(other) == why(same) == "" and autorelease.held(db.get_task(same)) == f"der Rollout von #{asks} wartet auf deine Antwort"
    card = mirror.changes(db.get_task(same), db.list_stages(same), None)[-1]
    assert "rollt der Autopilot selbst aus" in card["title"] and "wartet auf deine Antwort" in card["text"]
    rows = {w["task"]: w["hold"] for w in autoclose.status()["release"]["waiting"]}
    assert autoclose.status()["release"]["hold"] == "" and rows[same] and not rows[other]
    assert autorelease.tick() == other
    end(other)
    assert autorelease.tick() is None and db.start_release(same, 3, db.get_task(same)["updated_at"]) is None
    # Repos nobody knows could be the same.
    sql("UPDATE tasks SET repos_json='[]' WHERE id=?", asks)
    assert autorelease.held(db.get_task(other))
    db.answer_stage(asks, 3, "Ja")
    end(asks)
    assert autorelease.tick() == same


@pytest.mark.parametrize("verdict,ok", [("pass", False), ("wait", False), ("needs_input", False), ("fail", False)])
def test_failed_release_switches_off_and_tells(on, verdict, ok):
    tid = ready()
    autorelease.tick()
    t = end(tid, verdict, ok, "Nach dem Rollout: demo-web läuft nicht. Zurück auf dem alten Stand: demo-web.")
    s = db.list_stages(tid)[2]
    assert t["status"] != "done" and (s["status"], s["verdict"]) == ("done", "fail")
    autorelease.tick()
    card = on.posts[-1]
    assert card["title"].startswith("Rollout nicht geklappt") and "Zurück auf dem alten Stand" in card["text"]
    assert card["level"] == "important" and not autoclose.load_config()["release"]
    assert f"#{tid}" in autoclose.status()["release"]["note"]
    ready("Suche leer")
    assert autorelease.tick() is None


def test_a_pass_without_the_workers_look_does_not_count(on):
    tid = ready()
    autorelease.tick()
    out = '# Stage result\n```json\n{"verdict": "pass", "summary": "ok"}\n```'
    db.complete_stage(tid, 3, 1, out, {})
    assert db.list_stages(tid)[2]["verdict"] == "fail"


def test_stopped_before_anything_was_live_keeps_the_switch(on):
    tid = ready()
    autorelease.tick()
    db.fail_stage(tid, 3, 1, f"{stage_result.NOTHING_YET} Branch nicht übernommen: Tests rot")
    autorelease.tick()
    assert "wartet auf dich" in on.posts[-1]["text"] and autoclose.load_config()["release"]
    assert autorelease.tick() is None      # not a second time
    with pytest.raises(db.UserOnlyError):
        db.retry_stage(tid, 3, agent=True)
    assert db.retry_stage(tid, 3)["status"] == "running"
    assert db.list_stages(tid)[2]["released_by"] is None   # the user's tap: a normal release


def test_a_merge_by_an_agent_is_checked_before_it_goes_live(on):
    tid = ready()
    sql("UPDATE tasks SET autopilot='full' WHERE id=?", tid)
    autorelease.tick()
    limit = db.get_task(tid)["plan"]["max_stages"]
    t = db.fail_stage(tid, 3, 1, f"{stage_result.MERGED_ANEW} {REPO}: src/export.py")
    now = [(s["role"], s["status"], s["released_by"]) for s in db.list_stages(tid)[2:]]
    assert now == [("integration-ops", "skipped", "autopilot"), ("reviewer", "running", None), ("integration-ops", "pending", None)]
    assert "src/export.py" in db.list_stages(tid)[3]["goal"] and t["plan"]["max_stages"] == limit + 2
    assert autorelease.tick() is None and autoclose.load_config()["release"] and not autorelease.running(tid)
    assert on.posts[-1]["title"].startswith("Rollout verschoben") and "src/export.py" in on.posts[-1]["text"]
    # What came in with the merge is checked like the rest.
    diff(tid, CODE + "diff --git a/docker-compose.yml b/docker-compose.yml\n@@ -1 +1 @@\n-a: 1\n+a: 2\n")
    out = '# Stage result\n```json\n{"verdict": "pass", "summary": "ok"}\n```'
    db.complete_stage(tid, 4, 1, out, {})
    sql("UPDATE tasks SET updated_at=? WHERE id=?", iso(1), tid)
    assert autorelease.tick() is None and "docker-compose.yml" in why(tid)
    diff(tid)
    assert why(tid) == "" and autorelease.tick() == tid
    # The live branch may move twice; the third time the user decides.
    db.fail_stage(tid, 5, 1, f"{stage_result.MERGED_ANEW} {REPO}: src/export.py")
    db.complete_stage(tid, 6, 1, out, {})
    autorelease.tick()
    sql("UPDATE tasks SET updated_at=? WHERE id=?", iso(1), tid)
    assert autorelease.tick() == tid
    assert db.fail_stage(tid, 7, 1, f"{stage_result.MERGED_ANEW} {REPO}: src/export.py")["status"] == "failed"
    autorelease.tick()
    assert "wartet auf dich" in on.posts[-1]["text"] and autoclose.load_config()["release"]


def test_a_postponed_release_does_not_use_up_the_day(on):
    tid = ready()
    object.__setattr__(projects.current(), "autopilot_max_per_day", 1)
    assert autorelease.tick() == tid
    db.fail_stage(tid, 3, 1, f"{stage_result.MERGED_ANEW} {REPO}: src/export.py")
    autorelease.tick()
    assert autoclose.status()["release"]["today"] == 0 and autoclose.status()["release"]["hold"] == ""
    assert [e["event"] for e in autoclose.status()["log"][:2]] == ["release_held", "releasing"]
    db.request_next_stage(tid)
    db.complete_stage(tid, 4, 1, '# Stage result\n```json\n{"verdict": "pass", "summary": "ok"}\n```', {})
    sql("UPDATE tasks SET updated_at=? WHERE id=?", iso(1), tid)
    assert autorelease.tick() == tid and "schon 1" in autoclose.status()["release"]["hold"]


def test_after_a_merge_the_checker_looks_again_at_what_is_deleted(on):
    (projects.CONFIG_FILE.parent / "click-rules.yaml").write_text(f"{projects.current().id}: {{checker: data-engineer, rules: []}}")
    erases = CODE + "diff --git a/src/k.py b/src/k.py\n--- a/src/k.py\n+++ b/src/k.py\n@@ -1 +1 @@\n-a = 1\n+q('DELETE FROM x WHERE id=1')\n"
    tid = ready(touches=("live_data", "erase"))
    diff(tid, erases)
    plan = {**json.loads(db.get_task(tid)["plan_json"]), **dict.fromkeys(("erase_ok", "erase_seen"), click_rules.change_in_task(tid))}
    sql("UPDATE tasks SET autopilot='full', plan_json=? WHERE id=?", json.dumps(plan), tid)
    assert why(tid) == "" and autorelease.tick() == tid
    diff(tid, erases.replace("+a = 2", "+a = 3"))              # an agent put two states together
    db.fail_stage(tid, 3, 1, f"{stage_result.MERGED_ANEW} {REPO}: src/export.py")
    assert [(s["role"], s["status"]) for s in db.list_stages(tid)[2:]] == [
        ("integration-ops", "skipped"), ("data-engineer", "running"), ("reviewer", "pending"), ("integration-ops", "pending")]
    out = '# Stage result\n```json\n{"verdict": "pass", "summary": "ok"%s}\n```'
    db.complete_stage(tid, 4, 1, out % ', "deletes_right": true', {})
    db.complete_stage(tid, 5, 1, out % "", {})
    assert why(tid) == "" and autoclose.load_config()["release"]


def test_a_service_left_on_the_old_code_is_a_finding(on):
    tid = ready()
    autorelease.tick()
    ok = '# Stage result\n```json\n{"verdict": "pass", "summary": "läuft"}\n```'
    db.complete_stage(tid, 3, 1, ok, {"release": {"ok": True, "text": ""}, "services": {
        "old": {"web": "built from app"}, "said": {"jobs": "liest die Datei nicht.", "mail": "liest die Datei nicht"}, "locked": ["live-x"]}})
    s = db.list_stages(tid)[2]
    assert s["verdict"] == "pass" and [(f["id"], f["severity"], f["resolved"]) for f in s["findings"]] == [("DIENSTE", "med", False)]
    assert "nicht, warum: web." in s["summary"] and "jobs, mail (liest die Datei nicht)" in s["summary"] and "live-x" in s["summary"]
    assert db.get_task(tid)["status"] == "done" and any("DIENSTE" in str(f) for f in autoclose.open_findings(db.list_stages(tid)))


def test_the_users_own_release_is_not_sent_back(on):
    tid = ready()
    db.request_next_stage(tid)
    assert db.fail_stage(tid, 3, 1, f"{stage_result.MERGED_ANEW} x")["status"] == "failed" and len(db.list_stages(tid)) == 3


def test_an_answer_goes_on_with_the_same_release(on):
    tid = ready()
    autorelease.tick()
    out = '# Stage result\n```json\n{"verdict": "needs_input", "summary": "?", "questions": ["Weiter?"]}\n```'
    db.complete_stage(tid, 3, 1, out, {"release": {"ok": True, "text": ""}})
    assert db.get_task(tid)["status"] == "awaiting_input" and autorelease.tick() is None
    db.answer_stage(tid, 3, "ja")
    assert db.list_stages(tid)[2]["released_by"] == "autopilot"


def test_nothing_starts_without_the_record(on):
    tid = ready()
    on.chat_up = False
    assert autorelease.tick() is None and db.get_task(tid)["status"] == "plan_ready"


def test_the_switch(env, monkeypatch, tmp_path):  # noqa: F811
    no_rules(monkeypatch, tmp_path)
    path = "/api/lead-autopilot/demo"
    assert env.user("GET", path).json()["release"] is None
    assert env.user("POST", path, {"release": True}).status_code == 409      # not in this project
    p = allow(monkeypatch=monkeypatch)
    monkeypatch.setattr(projects, "all_projects", lambda: [p])
    with projects.use(p):
        assert env.client.post(path, json={"release": True}).status_code == 403   # agents
        tid = ready()
        assert autorelease.tick() is None                                      # off by default
        r = env.user("POST", path, {"release": True}).json()["release"]
        assert r["on"] and r["waiting"] == [{"task": tid, "title": "Export repariert", "reasons": [], "hold": ""}]
        env.user("POST", path, {"on": False})
        assert autorelease.tick() is None
        assert not env.user("POST", path, {"on": True}).json()["release"]["on"]
    with projects.use(allow(on=False, monkeypatch=monkeypatch)):
        assert not autoclose.set_release(True) and not autorelease.load()


def test_beside_live_repos_it_leaves_those_to_the_user(on, monkeypatch):
    here, there = ready("[RISK: live-strategy] Export repariert"), ready("[RISK: live-strategy] Suche leer")
    assert "echtes Geld" in why(here)                     # no live repos known: the tag counts
    with projects.use(allow(repos=["demo-swing"], monkeypatch=monkeypatch)):
        assert why(here) == ""
        sql("UPDATE tasks SET repos_json=? WHERE id=?", json.dumps(["demo-swing"]), there)
        state(there, repos={"demo-swing": {"ahead": 1, "unsaved": False, "new_hosts": []}},
              suites_evidence={"at": "x", "repos": {"demo-swing": {"ok": True}}})
        diff(there, repo="demo-swing")
        assert "Repo nur mit deinem Klick: demo-swing" in why(there) and "echtes Geld" in why(there)
        sql("UPDATE tasks SET title='Echtgeld-Konto [RISK: live-strategy]' WHERE id=?", here)
        assert "echtes Geld" in why(here)                 # said outside the tag


def test_the_roles_and_services_a_project_keeps_for_the_user(on):
    p = projects.current()
    object.__setattr__(p, "autopilot_release_roles", ("somebody-else",))
    tid = ready(services=["demo-web"])
    assert "startest nur du" in why(tid)
    object.__setattr__(p, "autopilot_release_roles", ("integration-ops",))
    object.__setattr__(p, "autopilot_click_services", ("shop-db", "sync-check"))
    assert why(tid) == ""
    for goal, hit in (("Rebuild and recreate demo-web. After the restart, check that sync-check stays clean.", ""),
                      ("Rebuild demo-web.\nThen recreate demo-shop-db with --no-deps.", "shop-db"),
                      ("Die Dienste sync-check und demo-web neu bauen und starten; danach shop-db prüfen.", "sync-check"),
                      ("On demo-shop-db run ALTER SYSTEM RESET log_connections.", "shop-db"),
                      ("Rebuild and recreate these services, one after the other:\n- demo-shop-db\n- demo-web", "shop-db"),
                      ("Affected services: demo-web, sync-check. Rebuild and recreate them.", "sync-check"),
                      ("Look at demo-shop-db. Change nothing.", "")):
        sql("UPDATE task_stages SET goal=? WHERE task_id=? AND seq=3", goal, tid)
        assert why(tid) == (f"startet Dienste neu, die nur du freigibst: {hit}" if hit else ""), goal


def test_a_service_kept_for_the_user_also_counts_when_no_goal_names_it(on, monkeypatch):
    """The worker has a release renew every service that contains the change; the final review notes which these are."""
    tid = ready()
    assert why(tid) == ""                   # this project keeps none
    object.__setattr__(projects.current(), "autopilot_click_services", ("shop-db", "sync-check"))
    assert "welche Dienste die Änderung enthalten" in why(tid)
    seen = dict(repos={REPO: {"ahead": 1, "unsaved": False, "new_hosts": []}}, suites_evidence=OK)
    for services, said in ((["demo-web"], ""), ([], ""), (None, "welche Dienste die Änderung enthalten"),
                           (["demo-sync-check", "demo-web"], "startet Dienste neu, die nur du freigibst: sync-check")):
        state(tid, services=services, **seen)
        assert (said in why(tid)) if said else why(tid) == "", services


def test_on_trial_it_only_notes(env, monkeypatch, tmp_path):  # noqa: F811
    no_rules(monkeypatch, tmp_path)
    env.posts = []
    monkeypatch.setattr(mirror, "_post", lambda ch, path, body: env.posts.append(body) or True)
    p = allow(on=False, monkeypatch=monkeypatch)
    object.__setattr__(p, "autopilot_trial", True)
    path = "/api/lead-autopilot/demo"
    monkeypatch.setattr(projects, "all_projects", lambda: [p])
    with projects.use(p):
        yes, no = ready(), ready("Kosten senken", touches=["costs"])
        autoclose.set_on(False)
        assert autorelease.tick() is None and not env.posts          # needs no switch
        got = env.user("GET", path).json()
        assert got["release"] is None and env.user("POST", path, {"release": True}).status_code == 409
        assert {e["task"]: (e["reasons"], e["ok"]) for e in got["release_trial"]["log"]} == {
            yes: ([], None), no: (["betrifft: Kosten oder Abo"], None)}
        autorelease.tick()
        assert len([r for r in autoclose.audit() if r["event"] == "looked"]) == 2      # once per answer
        sql("UPDATE task_stages SET findings_json=? WHERE task_id=? AND seq=2", json.dumps([{"id": "A", "severity": "high", "text": "x"}]), yes)
        autorelease.tick()
        assert autorelease.trial(autoclose.audit())["would"] == 0
        sql("UPDATE task_stages SET findings_json='[]' WHERE task_id=? AND seq=2", yes)
        autorelease.tick()
        db.request_next_stage(yes)                                    # the user's own click
        assert end(yes)["status"] == "done"
        t = autorelease.trial(autoclose.audit())
        assert (t["would"], t["good"], t["bad"], t["left"]) == (1, 1, 0, 1)
        got = env.client.get("/p/demo/api/tasks/releases").json()
        assert got["trial"] and {r["task"]: r["itself"] for r in got["looked"]} == {yes: False, no: False}
        assert autorelease.looked(time.time() + 60) == []
        # Planned anew: another stage has the number of the release now, and that it passed says nothing.
        sql("UPDATE task_stages SET role='implementation-engineer', status='done', verdict='pass' WHERE task_id=? AND seq=3", no)
        assert [r["task"] for r in autorelease.looked()] == [yes] and autorelease.trial(autoclose.audit())["left"] == 0


REASONS = {
    "strangers' words": (lambda t: sql("UPDATE tasks SET origin='outside' WHERE id=?", t), "nicht nur auf den Rollout"),
    "the user steps through it": (lambda t: sql("UPDATE tasks SET self_started=0, autopilot='off' WHERE id=?", t), "jede Stufe selbst"),
    "the user said not yet": (lambda t: sql("UPDATE tasks SET self_started=0, autopilot='full-bots', "
                                            "details='Bauen, aber noch nicht ausrollen.' WHERE id=?", t), "gegen den Rollout"),
    "tried before": (lambda t: sql("UPDATE task_stages SET attempt=1 WHERE task_id=? AND seq=3", t), "schon einmal"),
    "review failed": (lambda t: sql("UPDATE task_stages SET verdict='fail' WHERE task_id=? AND seq=2", t), "Prüfung"),
    "no review": (lambda t: sql("UPDATE task_stages SET status='skipped' WHERE task_id=? AND seq=2", t), "Prüfung"),
    "finding": (lambda t: sql("UPDATE task_stages SET findings_json=? WHERE task_id=? AND seq=2",
                              json.dumps([{"id": "A", "severity": "high", "text": "x"}]), t), "schwere Befunde"),
    "paused": (lambda t: sql("UPDATE tasks SET paused_reason='Budget' WHERE id=?", t), "pausiert"),
    "red tests": (lambda t: state(t, repos={REPO: {"ahead": 1}}, suites_evidence={"repos": {REPO: {"ok": False}}}), "Testlauf"),
    "no tests": (lambda t: state(t, repos={REPO: {"ahead": 1}}), "Testlauf"),
    "unknown repo": (lambda t: state(t, repos={"else": {"ahead": 1}}, suites_evidence=OK), "unbekannt"),
    "no state": (lambda t: state(t, repos=None), "unbekannt"),
    "unsaved": (lambda t: state(t, repos={REPO: {"ahead": 1, "unsaved": True}}, suites_evidence=OK), "nicht gespeichert"),
    "applying": (lambda t: triggers.request(triggers.web_dir(projects.current()) / "worktrees" / f"{t}.apply"), "Übernehmen"),
    "cut diff": (lambda t: diff(t, CODE + "\n…(gekürzt)…\n"), "zu viele"),
    "other repo in the diff": (lambda t: diff(t, repo="demo-swing"), "nicht vollständig"),
    "user wrote": (lambda t: say(t, (0.5, "user", {"text": "Moment"})), "geschrieben"),
    "agent busy": (lambda t: say(t, (0.5, "busy", {"busy": True})), "arbeitet"),
    "question": (lambda t: say(t, (0.5, "question", {"req_id": "q1"})), "offene Frage"),
}


@pytest.mark.parametrize("name", REASONS)
def test_stays_the_users_click(on, name):
    tid = ready()
    change, reason = REASONS[name]
    change(tid)
    assert reason in why(tid)
    assert autorelease.tick() is None and db.list_stages(tid)[2]["status"] == "pending" and not on.posts


@pytest.mark.parametrize("over,reason", [
    (dict(touches=None), "nicht klar"), (dict(touches=["unknown"]), "nicht klar"), (dict(touches=["costs"]), "Kosten"),
    (dict(touches=["publish"]), "Veröffentlichen"), (dict(title="Login: Sitzung läuft ab"), "Sicherheit")])
def test_red_lines(on, over, reason):
    tid = ready(**over)
    assert reason in why(tid) and autorelease.tick() is None


def change(path, line="x = 2"):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n+{line}\n"


@pytest.mark.parametrize("path,line,reason", [
    (".env", "A=1", "Einstellungen"), ("docker-compose.yml", "x", "Einstellungen"), ("app/Dockerfile", "x", "Einstellungen"),
    (".claude/settings.json", "x", "Einstellungen"), ("requirements.txt", "x==1", "Abhängigkeiten"),
    ("sql/init.sql", "x", "Schema"), ("src/auth/users.py", "x", "Anmeldung"), ("src/login.ts", "x", "Anmeldung"),
    ("src/session_store.py", "x", "Anmeldung"), ("web/datenschutz.html", "x", "Rechtstexte"), ("docs/agb.md", "x", "Rechtstexte"),
    ("src/db.py", '    cx.execute("ALTER TABLE a ADD b")', "Schema"), ("src/db.py", "SCHEMA_VERSION = 42", "Schema"),
    ("src/job.py", '    cx.execute("delete from offers")', "Löschen"),
])
def test_what_old_images_do_not_undo(on, path, line, reason):
    tid = ready()
    diff(tid, CODE + change(path, line))
    assert "ändert " in why(tid) and reason in why(tid)


@pytest.mark.parametrize("path,line", [
    ("tests/test_login.py", "x"), ("tests/test_db.py", 'c.execute("ALTER TABLE a ADD b")'), ("SESSION.md", "ALTER TABLE a"),
    ("CLAUDE.md", "Login"), ("config/providers.yml", "x: 1"), ("src/author.py", "x"), ("src/tokenizer.py", "x")])
def test_harmless_changes(on, path, line):
    tid = ready()
    diff(tid, CODE + change(path, line))
    assert why(tid) == ""


def new_file(path, text):
    body = "".join(f"+{x}\n" for x in text.split("\n"))
    return f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n{body}"


READS = """-- READ ONLY; nothing may be left, don't drop it
with z as (select p.id, (regexp_match(p.size, '1 kg = ([0-9;]+)', 'i'))[1]::numeric(10, 2) as printed /* ; */
           from "prices" p where p.valid_to >= current_date and p.unit in ('g', 'it''s'))
select id, round(printed / 2) from z where (select count(*) from z) > 0 order by id;
select 1"""


def test_a_new_query_that_only_reads_is_no_schema_change(on):
    tid = ready()
    diff(tid, CODE + new_file("runs/check.sql", READS))
    assert why(tid) == ""
    for text in (change("runs/check.sql", "select 1"),                       # a changed file: the diff shows a part
                 new_file("migrations/7.sql", "select 1"), new_file("runs/check.sql", "select 1\u2028; drop table a")):
        diff(tid, CODE + text)
        assert "Schema" in why(tid)


@pytest.mark.parametrize("text", [
    "", "-- nothing", "drop table a", "select 1; update a set b = 1", "with x as (delete from a returning *) select * from x",
    "select * into b from a", "select setval('s', 1)", "select pg_terminate_backend(1)", "select my_own(1)", 'select "my_own"(1)',
    "\\! rm -rf /", "\\copy a from 'x'", "copy a to program 'x'", "do $$ begin end $$", "select '--'; insert into a values (1)",
    "select '/*'; truncate a; select '*/'", "select e'\\'; drop table a; --'", "select 'open", "select /* open", "set role admin",
    "begin; alter table a add b int; commit", "select :'x'", "vacuum", "create view v as select 1"])
def test_everything_else_counts_as_a_change(text):
    assert not sql_reads.only_reads(text)


BACK = """-- as before
BEGIN;
UPDATE products SET type_id = NULL, source = 'rule; x', checked_at = '2026-01-02T03:04:05+00:00' WHERE id = 7;  -- Tea
update shop.products set price = 1.5, on_sale = true where id in (1, 2);
COMMIT;"""


def test_the_way_back_of_a_correction_is_no_schema_change(on):
    tid = ready()
    diff(tid, CODE + new_file(f"runs/task{tid}/back.sql", BACK))
    assert why(tid) == ""
    for path in ("runs/back.sql", f"runs/task{tid}0/back.sql", f"migrations/task{tid}/back.sql"):
        diff(tid, CODE + new_file(path, BACK))
        assert "Schema" in why(tid)


@pytest.mark.parametrize("text", [
    "", "begin; commit", "update a set b = 1", "update a set b = 1 where id > 0", "update a set b = 1 where id = 1 or true",
    "update a set b = (select 1) where id = 1", "update a set b = f() where id = 1", "update a set b = 1 where name = 'x'",
    "update a set b = 1 where id = 1; delete from a where id = 2", "update a set b = 1 where id = 1; drop table a",
    "update users set b = 1 where id = 1", "update a set is_admin = true where id = 1", "insert into a values (1)",
    "update a set b = 1 where id = 1 returning *", "update a set b = 1 from c where id = 1", "select 1",
    "update a set b = e'\\'' where id = 1"])
def test_more_than_putting_rows_back(text):
    assert not sql_reads.puts_rows_back(text)


def test_a_task_the_user_started_goes_live_too(on):
    tid = ready()
    sql("UPDATE tasks SET self_started=0, autopilot='full-bots' WHERE id=?", tid)
    assert why(tid) == "" and autorelease.tick() == tid
    assert db.list_stages(tid)[2]["released_by"] == "autopilot"


@pytest.fixture()
def one(on, monkeypatch):
    """A team with one release role: no guess which one is meant."""
    roles = dataclasses.replace(agent_roles.current(), CONFIRM_ROLES=frozenset({"integration-ops"}))
    monkeypatch.setattr(agent_roles, "current", lambda: roles)
    return on


def test_two_release_roles_are_not_guessed(on):
    tid = ready()
    forgotten(tid)
    autorelease.tick()
    assert len(db.list_stages(tid)) == 2


def forgotten(tid, hours=2, **cols):
    """Finished and reviewed, never merged: its plan had no release stage."""
    sql("DELETE FROM task_stages WHERE task_id=? AND seq=3", tid)
    for k, v in {"status": "done", "updated_at": iso(hours), **cols}.items():
        sql(f"UPDATE tasks SET {k}=? WHERE id=?", v, tid)


def test_a_rollout_the_plan_forgot_is_added_then_done(one):
    tid = ready()
    forgotten(tid)
    assert autorelease.tick() is None
    s = db.list_stages(tid)[-1]
    assert (s["seq"], s["role"], s["status"], db.get_task(tid)["status"]) == (3, "integration-ops", "pending", "plan_ready")
    assert "Rebuild" in s["goal"] and autoclose.audit()[-1]["event"] == "release_added"
    assert asked(one, tid)[1:] == (False, False)
    assert autorelease.tick(time.time() + 150) == tid
    assert end(tid)["status"] == "done"
    assert autorelease.tick(time.time() + 300) is None and len(db.list_stages(tid)) == 3


NOT_ADDED = {
    "old": lambda t: forgotten(t, hours=80),
    "strangers' words": lambda t: forgotten(t, origin="outside"),
    "nothing to go live": lambda t: forgotten(t, details="Nur Notizen. Kein Deploy nötig."),
    "red line": lambda t: (forgotten(t), sql("UPDATE tasks SET plan_json=? WHERE id=?", json.dumps({"touches": ["security"]}), t)),
    "nothing to merge": lambda t: (forgotten(t), state(t, repos={REPO: {"ahead": 0}}, suites_evidence=OK)),
    "tests red": lambda t: (forgotten(t), state(t, repos={REPO: {"ahead": 1}}, suites_evidence={"repos": {REPO: {"ok": False}}})),
    "the user skipped it": lambda t: (sql("UPDATE task_stages SET status='skipped' WHERE task_id=? AND seq=3", t),
                                      sql("UPDATE tasks SET status='done' WHERE id=?", t)),
    "review failed": lambda t: (forgotten(t), sql("UPDATE task_stages SET verdict='fail' WHERE task_id=? AND seq=2", t)),
    "switched off": lambda t: (forgotten(t), autoclose.set_release(False)),
}


@pytest.mark.parametrize("name", NOT_ADDED)
def test_a_rollout_is_not_added(one, name):
    tid = ready()
    NOT_ADDED[name](tid)
    before = db.list_stages(tid)
    autorelease.tick()
    assert db.list_stages(tid) == before and db.get_task(tid)["status"] == "done"


def test_the_user_stops_it(on):
    from agent_team.tasks import autostart
    tid = ready()
    autorelease.tick()
    autostart.users_no(db.get_task(tid))
    assert not autoclose.load_config()["release"]


def asked(env, tid):  # noqa: F811
    """(card of the lead, inbox, title in the task chat): who has to act."""
    from agent_team import inbox
    rows = env.client.get("/p/demo/api/tasks/closeout").json()
    t, stages = db.get_task(tid), db.list_stages(tid)
    old = {**mirror.snapshot(t, stages), "status": "running"}
    (card,) = mirror.changes(t, stages, old)
    return (tid in [r["id"] for r in rows], tid in [i["task_id"] for i in inbox.items_for(projects.current())],
            card["title"].startswith("🔐 Freigabe nötig"))


def test_nobody_is_asked_for_what_it_rolls_out_itself(on):
    tid = ready()
    assert asked(on, tid) == (False, False, False)
    say(tid, (0.1, "busy", {"busy": True}))              # its summary is being written: passes by itself
    assert asked(on, tid) == (False, False, False)
    say(tid, (0.05, "busy", {"busy": False}), (0.04, "user", {"text": "Moment"}))
    assert asked(on, tid) == (True, True, True)


def test_asked_again_when_it_is_off_or_full(on):
    tid = ready()
    object.__setattr__(projects.current(), "autopilot_max_per_day", 0)
    assert asked(on, tid) == (True, True, True)
    object.__setattr__(projects.current(), "autopilot_max_per_day", 3)
    assert asked(on, tid) == (False, False, False)
    autoclose.set_release(False)
    assert asked(on, tid) == (True, True, True)


def found(tid, seq, **f):
    sql("UPDATE task_stages SET findings_json=? WHERE task_id=? AND seq=?",
        json.dumps([{"id": "DAT-2", "severity": "high", "text": "zwei falsche Zeilen", "resolved": False, **f}]), tid, seq)


def test_a_finding_the_release_corrects_does_not_hold_it_up(on):
    tid = ready()
    found(tid, 1, by_release=True)
    found(tid, 2)                       # the last gate does not say so: a defect
    assert why(tid) == "offene schwere Befunde"
    found(tid, 2, by_release=True)
    assert why(tid) == "" and autorelease.tick() == tid


def test_a_step_of_the_user_holds_up_the_rollout_only_if_it_has_to_come_first(on):
    """A later check that does not repeat the finding has not settled it."""
    tid = ready()
    step = {"id": "U", "by_user": True, "text": "make key", "severity": "low"}
    sql("UPDATE task_stages SET findings_json=? WHERE task_id=? AND seq=1", json.dumps([step]), tid)
    assert why(tid) == ""
    card = mirror.changes(db.get_task(tid), db.list_stages(tid), {"status": "running", "stages": {}})[-1]["text"]
    assert card.startswith("Für den Rollout musst du nichts tun") and "make key" in card
    sql("UPDATE task_stages SET findings_json=? WHERE task_id=? AND seq=1", json.dumps([{**step, "severity": "high"}]), tid)
    assert why(tid) == autorelease.STEP_FIRST


@pytest.mark.parametrize("findings,good", [([], False), ([{"id": "DAT-2", "resolved": False}], False),
                                           ([{"id": "DAT-2", "severity": "high", "text": "0 Zeilen", "resolved": True}], True)])
def test_the_release_has_to_prove_the_correction(on, findings, good):
    tid = ready()
    found(tid, 2, by_release=True)
    autorelease.tick()
    out = "# Stage result\n```json\n" + json.dumps({"verdict": "pass", "summary": "ok", "findings": findings}) + "\n```"
    db.complete_stage(tid, 3, 1, out, {"release": {"ok": True, "text": ""}})
    s = db.list_stages(tid)[2]
    assert s["verdict"] == ("pass" if good else "fail")
    assert good or "DAT-2" in s["summary"]
    assert autoclose._finding_refusals(db.list_stages(tid), {}) == [] or not good


RESTORED = "Der Rollout ist nicht bestanden, die Dienste liefen aber. Zurück auf dem alten Stand: demo-web. " + stage_result.ALL_BACK


def failed_once(on, text=RESTORED, gate="pass", merged=True):
    """Its release failed; a new review and a new release stage follow."""
    tid = ready()
    assert autorelease.tick() == tid
    end(tid, "pass", False, text)
    autorelease.tick()
    assert autoclose.set_release(True)      # the user switched it on again
    for seq, role in ((4, "reviewer"), (5, "integration-ops")):
        sql("INSERT INTO task_stages (task_id, seq, role, kind, goal, status, verdict, finished_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'x', ?, ?, ?, '', '')", tid, seq, role, "advise" if seq == 4 else "implement",
            *(("pending", None, None) if seq == 5 else ("done", gate, iso(1))))
    sql("UPDATE tasks SET status='plan_ready', updated_at=? WHERE id=?", iso(1), tid)
    if merged:
        state(tid, **{"repos": {REPO: {"ahead": 0, "unsaved": False}, ".": {"ahead": 0}}, "pending": False,
                      "applied": [f"{REPO} → main abc"], "suites_evidence": OK})
        diff(tid, "")
    return tid


def test_one_second_try_after_a_clean_way_back(on):
    tid = failed_once(on)
    assert why(tid) == "" and autorelease.tick() == tid
    out = "# Stage result\n```json\n" + json.dumps({"verdict": "fail", "summary": "x"}) + "\n```"
    db.complete_stage(tid, 5, 1, out, {"release": {"ok": False, "text": RESTORED}})
    for seq, role in ((6, "reviewer"), (7, "integration-ops")):
        sql("INSERT INTO task_stages (task_id, seq, role, kind, goal, status, verdict, finished_at, created_at, updated_at) "
            "VALUES (?, ?, ?, 'advise', 'x', ?, ?, ?, '', '')", tid, seq, role,
            *(("pending", None, None) if seq == 7 else ("done", "pass", iso(1))))
    sql("UPDATE tasks SET status='plan_ready' WHERE id=?", tid)
    assert "hatte schon einen Rollout" in why(tid)      # no third one


@pytest.mark.parametrize("text", ["Zurück: demo-web. ACHTUNG, danach noch nicht in Ordnung: demo-web fehlt.", "Unklar.",
                                  "Nach dem Rollout: demo-web fehlt. " + stage_result.NOTHING_BACK])
def test_no_second_try_while_the_old_state_is_not_back(on, text):
    assert "hatte schon einen Rollout" in why(failed_once(on, text))


def test_no_second_try_after_the_users_release_or_without_a_new_review(on):
    tid = failed_once(on, gate="fail")
    assert "hatte schon einen Rollout" in why(tid)
    tid = failed_once(on)
    sql("UPDATE task_stages SET released_by=NULL WHERE task_id=? AND seq=3", tid)
    assert "hatte schon einen Rollout" in why(tid) and "keine Änderung" in why(tid)


def test_a_second_try_with_new_work_is_checked_like_any_other(on):
    tid = failed_once(on, merged=False)
    assert why(tid) == ""
    diff(tid, CODE + change("docker-compose.yml", "x"))
    assert "Einstellungen" in why(tid)


def guide(tid, path, *lines):
    text = "".join(f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n" + "".join(f"+{x}\n" for x in lines))
    d = projects.current().control_dir / "worktrees" / f"{tid}.diff"
    d.write_text(d.read_text() + f"##### . (main...task/{tid})\n a | 2 +-\n\n{text}")


@pytest.mark.parametrize("path,line,good", [
    (".claude/skills/app-test/SKILL.md", "Prüfe auch das Abzeichen.", True), (".claude/skills/app-test/scripts/look.py", "a = 1", True),
    (".claude/skills/app-test/SKILL.md", "allowed-tools: Bash", False), (".claude/skills/app-test/SKILL.md", "hooks:", False),
    (".claude/skills/app-test/.env", "A=1", False), (".claude/settings.json", "x", False), (".agents/team/team.yaml", "x", False),
    (".claude/agents/reviewer.md", "x", False), ("CLAUDE.md", "x", False)])
def test_a_guide_for_agents_holds_nothing_up(on, path, line, good):
    tid = ready(repos={REPO: {"ahead": 1, "unsaved": False, "new_hosts": []}, ".": {"ahead": 1, "unsaved": False, "new_hosts": []}})
    guide(tid, path, line)
    assert (why(tid) == "") is good, why(tid)


def in_hours(h):
    from datetime import datetime, timedelta
    return (datetime.now(stage_result.BERLIN) + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M")


def finish(tid, **f):
    out = "# Stage result\n```json\n" + json.dumps({"verdict": "pass", "summary": "ok", "findings": [
        {"id": "DAT-2", "severity": "high", "text": "zeigt erst der nächste Lauf", "resolved": False, **f}]}) + "\n```"
    db.complete_stage(tid, 3, 1, out, {"release": {"ok": True, "text": ""}})
    return db.list_stages(tid)[2]


@pytest.mark.parametrize("when", ["heute Abend", in_hours(-5), in_hours(24 * 30), ""])
def test_a_proof_without_a_usable_time_is_none(on, when):
    tid = ready()
    found(tid, 2, by_release=True)
    autorelease.tick()
    assert finish(tid, proof_from=when)["verdict"] == "fail"


def test_a_proof_that_only_a_later_job_can_give(on):
    tid = ready()
    found(tid, 2, by_release=True, severity="low")
    autorelease.tick()
    assert finish(tid, proof_from=in_hours(6), severity="low")["verdict"] == "pass"
    autorelease.tick()                                              # settles it: stays live, the switch stays on
    assert autoclose.load_config()["release"] and autoclose.audit()[-1]["event"] == "released"
    assert any("Der Nachweis" in str(p) for p in on.posts)
    closeout = lambda: [r for r in on.client.get("/p/demo/api/tasks/closeout").json() if r["id"] == tid]  # noqa: E731
    stages = db.list_stages(tid)
    label = autoclose.finding_label(3, {"id": "DAT-2"})
    assert closeout() == []                                         # nothing to judge yet
    assert any("erst ab" in x for x in autoclose._finding_refusals(stages, {label: "gesehen"}))
    sql("UPDATE task_stages SET findings_json=replace(findings_json, ?, ?) WHERE task_id=? AND seq=3",
        stages[2]["findings"][0]["proof_from"], in_hours(-1), tid)
    stages = db.list_stages(tid)
    (row,) = closeout()
    assert [f["label"] for f in row["open_findings"]] == [label] and "jetzt möglich" in row["open_findings"][0]["text"]
    assert autoclose._finding_refusals(stages, {}) != []            # low, and still open without its proof
    assert autoclose._finding_refusals(stages, {label: "gesehen"}) == []


def test_a_severe_one_needs_the_proof_not_a_follow_up(on):
    tid = ready()
    found(tid, 2, by_release=True)
    autorelease.tick()
    finish(tid, proof_from=in_hours(0))
    stages, label = db.list_stages(tid), autoclose.finding_label(3, {"id": "DAT-2"})
    later = 9e9
    assert autoclose._finding_refusals(stages, {label: {"id": 7}}, later) != []
    assert autoclose._finding_refusals(stages, {label: "gesehen"}, later) == []


def test_what_the_weekly_report_gets(on):
    mine, users = ready(), ready("Suche leer")
    first = autorelease.tick()
    end(first)
    second = ({mine, users} - {first}).pop()
    db.request_next_stage(second)
    db.complete_stage(second, 3, 1, '# Stage result\n```json\n{"verdict": "fail", "summary": "x"}\n```', {})
    by = on.client.post("/p/demo/api/tasks", json={"title": "Preis falsch", "caused_by": first}).json()
    db.create_task("Bild fehlt", "", 2, [], caused_by=second)
    assert db.create_task("Ohne Ursache", "", 2, [], caused_by=999)["caused_by"] is None      # no such task
    got = on.client.get("/p/demo/api/tasks/releases").json()
    assert {(r["id"], r["itself"], r["ok"]) for r in got["rollouts"]} == {(first, True, True), (second, False, False)}
    assert [(f["id"] == by["id"], f["by"], f["itself"]) for f in got["found"]] == [(True, first, True), (False, second, False)]
    assert db.releases("2999-01-01") == {"rollouts": [], "found": []}


def test_the_users_card_says_why_the_autopilot_leaves_it(on):
    tid = ready()
    found(tid, 2)
    task, stages = db.get_task(tid), db.list_stages(tid)
    assert autorelease.why_user(task, stages) == "offene schwere Befunde"
    row = next(r for r in on.client.get("/p/demo/api/tasks/closeout").json() if r["id"] == tid)
    assert row["not_released"] == "offene schwere Befunde"
    autoclose.set_release(False)
    assert autorelease.why_user(task, stages) == ""
