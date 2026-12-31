"""The lead's autopilot starts clearly needed ideas (tasks/autostart.py)."""

from __future__ import annotations

import datetime as dt

import pytest

from agent_team import projects
from agent_team.tasks import autoclose, autostart, db
from test_autoclose import env, iso, sql  # noqa: F401

BODY = {"note": "Preis falsch, heute nachgeprüft.", "complexity": "low", "complexity_reason": "Klein.",
        "touches": [], "same_topic": [], "question": False, "later": False}


@pytest.fixture()
def on(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(db, "budget_gate", lambda: (True, ""))
    assert autoclose.set_start(True)
    return env


N = iter(range(10**6))
TITLES = ["Kaffee fehlt", "Rabatt doppelt", "Suche leer", "Karte verschoben", "Uhrzeit springt", "Menge gerundet"]


def idea(title=None, details="x", repos=("demo-monitoring",)):
    return db.create_task(title or TITLES[next(N) % len(TITLES)], details, 2, list(repos))["id"]


def ask(env, tid, **over):  # noqa: F811
    body = {**BODY, "updated_at": db.get_task(tid)["updated_at"], **over}
    return env.client.post(f"/p/demo/api/tasks/{tid}/autostart", json=body)


def refused(env, tid, **over):  # noqa: F811
    before = db.get_task(tid)["status"]
    r = ask(env, tid, **over)
    assert r.status_code == 409, r.text
    assert db.get_task(tid)["status"] == before and not env.cards
    return " | ".join(r.json()["detail"]["refused"])


def test_starts_and_records_first(on):
    tid = idea()
    r = ask(on, tid)
    assert r.status_code == 200 and r.json() == {"result": "started"}, r.text
    t = db.get_task(tid)
    assert (t["status"], t["mode"], t["self_started"], t["complexity"]) == ("planning", "pipeline", 1, "low")
    (card, _), = on.cards
    assert card["title"].startswith(f"Selbst gestartet: #{tid}") and "heute nachgeprüft" in card["text"]
    assert [b["data"] for row in card["buttons"] for b in row] == [f"stop:{tid}", f"goto:{tid}"]
    assert tid in [c.task_id for c in projects.task_channels()]
    assert [r["event"] for r in autoclose.audit()][-2:] == ["starting", "started"]
    assert autoclose.status()["start"]["today"] == 1


def test_off_by_default_and_needs_the_autopilot(env):  # noqa: F811
    tid = idea()
    assert refused(env, tid) == "ausgeschaltet"
    assert env.client.post("/api/lead-autopilot/demo", json={"start": True}).status_code == 403   # agents
    r = env.user("POST", "/api/lead-autopilot/demo", {"start": True})
    assert r.status_code == 200 and r.json()["start"]["on"] is True and r.json()["on"] is True
    env.user("POST", "/api/lead-autopilot/demo", {"on": False})
    assert refused(env, tid) == "ausgeschaltet"
    assert env.user("POST", "/api/lead-autopilot/demo", {"start": True}).status_code == 409
    # on again does not bring it back
    assert env.user("POST", "/api/lead-autopilot/demo", {"on": True}).json()["start"]["on"] is False
    for bad in ({"start": "ja"}, {}, {"on": True, "start": True}, [1]):
        assert env.user("POST", "/api/lead-autopilot/demo", bad).status_code == 400


REFUSED = {
    "high": (dict(complexity="high"), {}, "Aufwand hoch"),
    "no estimate": (dict(complexity=None), {}, "Aufwand unbekannt"),
    "touches": (dict(touches=["money"]), {}, "echtes Geld"),
    "touches missing": (dict(touches=None), {}, "unklar, was"),
    "touches unknown": (dict(touches=["rollout"]), {}, "unklar, was"),
    "question": (dict(question=True), {}, "Frage"),
    "question missing": (dict(question=None), {}, "Frage"),
    "later": (dict(later=True), {}, "später dran"),
    "later missing": (dict(later=None), {}, "später dran"),
    "same topic": (dict(same_topic=[7]), {}, "#7"),
    "same topic missing": (dict(same_topic=None), {}, "Thema"),
    "live repo": ({}, dict(repos=["demo-swing"]), "Live-Repo"),
    "no repo": ({}, dict(repos=[]), "unbekannt"),
    "unknown repo": ({}, dict(repos=["elsewhere"]), "unbekannt"),
    "deletes": (dict(touches=["delete"]), {}, "Löschen"),
    "live data": (dict(touches=["live_data"]), {}, "Live-Daten"),
    "legal": ({}, dict(title="Datenschutz anpassen"), "Rechtliches"),
    "money in the note": (dict(note="Betrifft das Live-Konto"), {}, "echtes Geld"),
    "stale": (dict(updated_at=iso(9)), {}, "inzwischen geändert"),
}


@pytest.mark.parametrize("name", REFUSED)
def test_stays_the_users_click(on, name):
    over, task, why = REFUSED[name]
    assert why in refused(on, idea(**task), **over)


def test_its_own_rollout_is_no_reason(on):
    assert ask(on, idea(details="Danach Image bauen und deployen.")).status_code == 200


def test_the_users_estimate_wins(on):
    tid = idea()
    db.set_complexity(tid, "high", "Du", by="user")
    assert "Aufwand hoch" in refused(on, tid)


def test_only_new_ideas_nobody_put_away(on):
    running, parked = idea(), idea()
    db.request_plan(running)
    assert "keine neue Idee" in refused(on, running)
    on.user("POST", f"/p/demo/api/tasks/{parked}/backlog")
    on.client.post(f"/p/demo/api/tasks/{parked}/restore")     # the lead may bring it back …
    assert db.get_task(parked)["status"] == "new"
    assert "weggelegt" in refused(on, parked)                 # … but not start it


@pytest.mark.parametrize("how", ["merge", "done", "close"])
def test_put_away_another_way(on, how):
    tid, other = idea(title="Alpha kaputt"), idea(title="Bravo fehlt")
    r = on.user("POST", f"/p/demo/api/tasks/{tid}/{how}", {"into": other} if how == "merge" else None)
    assert r.status_code == 200, r.text
    on.client.post(f"/p/demo/api/tasks/{tid}/{'reopen' if how == 'done' else 'restore'}")
    assert db.get_task(tid)["status"] in ("new", "refined")
    assert "weggelegt" in refused(on, tid)
    assert autoclose.status()["start"]["on"] is True


def test_one_with_a_card_starts_as_from_the_users_tap(on):
    tid = idea()
    db.propose_task(tid, "n")
    assert ask(on, tid).status_code == 200 and db.get_task(tid)["self_started"] == 1


@pytest.mark.parametrize("title,line", [
    ("Marktdaten-Abo abschließen", "Kosten"), ("Bezahlte API für Bilder nutzen", "Kosten"),
    ("Firewall-Regel lockern", "Sicherheit"), ("CORS auf * setzen", "Sicherheit"),
    ("Sicherheit: langsame Anfragen blockieren die App", "Sicherheit"), ("Gäste sehen Listen ohne Anmeldung", "Sicherheit"),
    ("Admin-Seite im LAN erreichbar machen", "Sicherheit"), ("Bot scharf schalten", "echtes Geld"),
    ("Strategie auf live umstellen", "echtes Geld"), ("Hebel erhöhen", "echtes Geld"),
    ("Tests: Zahlung auslösen", "echtes Geld"), ("Session-Cookie der App gilt ein Jahr", "Sicherheit")])
def test_red_lines_by_title(on, title, line):
    assert line in refused(on, idea(title=title))


@pytest.mark.parametrize("touch", ["money", "costs", "security", "delete", "live_data"])
def test_what_the_lead_names_holds(on, touch):
    assert "betrifft" in refused(on, idea(), touches=[touch])


@pytest.mark.parametrize("title", [
    "Position 3 auf dem Zettel: Kaufland kaufst du doppelt", "Zucker kostet 11,10 € je kg", "Angebot: Cat Premium fehlt",
    "Suchtokens falsch getrennt", "DB-Vertrag der Preise verletzt", "Tests: Login ohne Code",
    "Scraper: Session läuft ab, Preise veraltet", "Preise fehlen: Cloudflare blockt den Abruf",
    "Rate-Limit beim Laden: Preise von gestern", "Port 10 Jahre: falscher Preis"])
def test_wrong_prices_may_start_where_the_project_says_so(on, monkeypatch, title):
    import dataclasses
    p = dataclasses.replace(projects._registry["demo"], autopilot_allow=("live_data",))
    monkeypatch.setitem(projects._registry, "demo", p)
    r = ask(on, idea(title=title, details="Kein Echtgeld, nichts löschen, .env bleibt."), touches=["live_data"],
            note="Auf live nachgeprüft, kein Echtgeld betroffen.")
    assert r.status_code == 200, r.text


def test_a_repo_that_needs_the_users_click(on, monkeypatch):
    import dataclasses
    p = dataclasses.replace(projects._registry["demo"], autopilot_click_repos=("monitoring",))      # short name
    monkeypatch.setitem(projects._registry, "demo", p)
    assert "nur mit deinem Klick" in refused(on, idea())
    assert "nur mit deinem Klick" in refused(on, idea(repos=["monitoring"]))
    with projects.use(p):
        assert not db._autopilot_allows({"autopilot": "full-bots", "repos": ["demo-monitoring"], "self_started": 1},
                                        {"role": "implementation-engineer", "kind": "implement"})


def test_a_typo_in_click_repos_opens_nothing(on, monkeypatch):
    import dataclasses
    p = dataclasses.replace(projects._registry["demo"], autopilot_click_repos=("demo-monitorin",))
    monkeypatch.setitem(projects._registry, "demo", p)
    assert "unbekannte Repos: demo-monitorin" in refused(on, idea())


def plan(tid, touches=None, **more):
    import json
    body = {"exit_criteria": ["ok"], "stages": [{"role": "reviewer", "goal": "g"}, {"role": "reviewer", "goal": "h"}],
            "repos": ["demo-monitoring"], **more}
    if touches is not None:
        body["touches"] = touches
    with projects.use(projects.get("demo")):
        return db.complete_plan(tid, f"# Plan\n```json\n{json.dumps(body)}\n```")


@pytest.mark.parametrize("touches,waits", [
    (["security"], "Sicherheit"), (["costs", "live_data"], "Kosten"), (["neu", "anders"], "nicht klar"), (None, "nicht klar"),
    (["legal"], "Rechtliches"), (["source", "live_data"], "Datenquelle"), (["privacy"], "Nutzerdaten"),
    ([], ""), (["none"], ""), (["live_data", "publish"], "")])
def test_a_plan_that_crosses_a_red_line_waits_for_the_user(on, touches, waits):
    from agent_team.tasks import decide, mirror, red_lines
    tid = idea()
    assert ask(on, tid).status_code == 200
    t = plan(tid, touches)
    assert t["status"] == ("plan_ready" if waits else "running")
    if not waits:
        return
    stages = db.list_stages(tid)
    first = mirror.available_actions(t, stages)[0]
    assert waits in first["confirm"] and first["confirm"].count(waits) == 1
    assert waits in t["red_lines_text"] and decide.choices(t, stages) == []
    named = first["data"].split(":")[3].split("+")
    assert any("hält hier an" in a["text"] and waits in a["text"] for a in mirror.changes(t, stages, None))
    url = f"/p/demo/api/tasks/{tid}/stages/next"
    assert on.client.post(url, json={"seq": 1}).status_code == 403
    r = on.user("POST", url, {"seq": 1})                            # a button that did not name it
    assert r.status_code == 409 and "aktuellen Knopf" in r.text and red_lines.open_in(db.get_task(tid)) == named
    assert on.user("POST", url, {"seq": 1, "ok": named}).status_code == 200
    assert red_lines.open_in(db.get_task(tid)) == []                # seen: the rest of this plan goes on
    sql("UPDATE tasks SET status='planning' WHERE id=?", tid)
    sql("UPDATE task_stages SET status='done', verdict='fail' WHERE task_id=? AND seq=1", tid)
    again = plan(tid, touches)["status"]
    assert again == ("plan_ready" if "unknown" in named else "running")     # "not said" counts for one plan only
    sql("UPDATE tasks SET status='planning' WHERE id=?", tid)
    sql("UPDATE task_stages SET status='done', verdict='fail' WHERE task_id=? AND status='running'", tid)
    assert plan(tid, ["money"])["status"] == "plan_ready"           # something new: asks again


def test_the_users_own_task_and_an_older_plan_go_on(on):
    from agent_team.tasks import red_lines
    tid = idea()
    db.request_plan(tid)
    assert plan(tid, ["security"])["status"] == "running"
    assert red_lines.open_in({"self_started": 1, "plan": db._plan_from_json("{}")}) == []


@pytest.mark.parametrize("own,status", [(1, 403), (0, 200)])
def test_no_agent_answers_for_the_user_in_a_self_started_task(on, own, status):
    tid = idea()
    db.request_plan(tid)
    sql("UPDATE tasks SET status='awaiting_input', self_started=? WHERE id=?", own, tid)
    sql("INSERT INTO task_stages (task_id, seq, role, kind, goal, status, attempt, created_at, updated_at) "
        "VALUES (?, 1, 'reviewer', 'advise', 'x', 'awaiting_input', 1, '', '')", tid)
    r = on.client.post(f"/p/demo/api/tasks/{tid}/stages/1/answer", json={"text": "Ja."})
    assert r.status_code == status, r.text


@pytest.mark.parametrize("cfg", [{"allow": ["money"]}, {"allow": "live_data"}, {"alow": []}, ["live_data"],
                                 {"max_level": "hoch"}, {"max_level": None}, {"max_per_day": 0}, {"max_per_day": True},
                                 {"max_per_day": "8"}, {"max_per_day": 99}, {"release": "probe"}, {"release_roles": "ops"},
                                 {"click_services": [""]}])
def test_a_wrong_setting_stops_the_app_instead_of_opening_it(cfg):
    with pytest.raises(ValueError):
        projects._autopilot("shop", cfg)


def test_the_setting(on):
    got = projects._autopilot("shop", {"allow": ["live_data"], "click_repos": ["shop-infra"]})
    assert got == {"autopilot_allow": ("live_data",), "autopilot_click_repos": ("shop-infra",),
                   "autopilot_max_level": "medium", "autopilot_max_per_day": 3, "autopilot_release": False,
                   "autopilot_trial": False, "autopilot_release_roles": (), "autopilot_click_services": ()}
    got = projects._autopilot("shop", {"max_level": "high", "max_per_day": 8})
    assert (got["autopilot_max_level"], got["autopilot_max_per_day"]) == ("high", 8)
    assert projects._autopilot("shop", None)["autopilot_allow"] == ()
    assert projects._autopilot("shop", {"release": True})["autopilot_release"] is True
    got = projects._autopilot("shop", {"release": "trial", "release_roles": ["ops"], "click_services": ["shop-db"]})
    assert got["autopilot_release"] is False and got["autopilot_trial"] is True
    assert (got["autopilot_release_roles"], got["autopilot_click_services"]) == (("ops",), ("shop-db",))
    with pytest.raises(ValueError):
        projects._autopilot("shop", {"release": "ja"})


def test_deleting_and_live_data_are_the_leads_to_say(on):
    assert ask(on, idea(details="Doppelte nur melden, nicht in der Live-DB löschen.")).status_code == 200


def test_open_cards_for_the_lead(on):
    good, bad, plain = idea(title="Alpha kaputt"), idea(title="Echtgeld-Konto falsch"), idea(title="Bravo fehlt")
    gone = idea(title="Charlie leer")
    for t in (good, bad, gone):
        db.propose_task(t, "Risiko: nichts zu löschen", "high")     # the note is written anew, the estimate too
    on.user("POST", f"/p/demo/api/tasks/{gone}/close", {"reason": "x"})
    got = on.client.get("/p/demo/api/tasks/startable").json()
    assert got["on"] is True and got["limits"] == []
    assert [t["id"] for t in got["cards"]] == [good] and got["cards"][0]["details"] == "x"
    assert [(t["id"], t["reasons"]) for t in got["kept"]] == [(bad, ["betrifft: echtes Geld"])]
    autoclose.set_start(False)
    assert on.client.get("/p/demo/api/tasks/startable").json()["on"] is False


def test_urgent_ideas_of_agents_come_without_a_card(on):
    mark = "x\n\n(Vorschlag des Scouts qa)"
    urgent, users = idea(title="Alpha kaputt", details=mark), idea(title="Bravo fehlt")
    later, money = idea(title="Charlie leer", details=mark), idea(title="Echtgeld-Konto falsch", details=mark)
    for t, prio in ((urgent, 1), (users, 1), (later, 2), (money, 1)):
        db.update_task(t, prio=prio)
    got = on.client.get("/p/demo/api/tasks/startable").json()
    assert [t["id"] for t in got["ideas"]] == [urgent] and got["cards"] == got["kept"] == []


def test_no_room_is_told_apart_from_a_refusal(on, monkeypatch):
    tid = idea()
    assert ask(on, tid, question=True).json()["detail"]["limit"] is False
    monkeypatch.setattr(db, "budget_gate", lambda: (False, "voll"))
    assert ask(on, tid).json()["detail"]["limit"] is True


@pytest.mark.parametrize("repos", [[], ["elsewhere"]])
def test_unknown_repos_also_without_live_ones(on, monkeypatch, repos):
    monkeypatch.setattr(autoclose, "_repo_refusals", lambda t: [])    # what a project without live repos gets
    assert "Repos unbekannt" in refused(on, idea(repos=repos))


def test_nothing_similar_under_way(on):
    other = idea(title="Kaffeepreis im Vergleich falsch")
    db.request_plan(other)
    assert f"#{other}" in refused(on, idea(title="Kaffeepreis im Vergleich ist falsch"))


def test_limits(on, monkeypatch):
    a, b, c, d = (idea(title=t) for t in ("Alpha kaputt", "Bravo fehlt", "Charlie leer", "Delta springt"))
    assert ask(on, a).status_code == ask(on, b).status_code == 200
    on.cards.clear()
    assert "laufen schon 2" in refused(on, c)
    sql("UPDATE tasks SET status='plan_ready' WHERE id=?", a)     # waits for the user: not running
    monkeypatch.setattr(db, "budget_gate", lambda: (False, "Woche fast voll"))
    assert "Budget: Woche fast voll" in refused(on, c)
    monkeypatch.setattr(db, "budget_gate", lambda: (True, ""))
    assert ask(on, c).status_code == 200
    on.cards.clear()
    sql("UPDATE tasks SET status='done' WHERE id IN (?, ?)", b, c)
    assert "schon 3 Starts" in refused(on, d)
    assert not autostart.limits(autoclose.audit(), now=__import__("time").time() + autostart.DAY_S + 1)


def test_own_limits_of_the_project(on, monkeypatch):
    import dataclasses
    big = idea(title="Umbau fehlt")
    assert "Aufwand hoch" in refused(on, big, complexity="high")
    p = dataclasses.replace(projects._registry["demo"], autopilot_max_level="high", autopilot_max_per_day=1)
    monkeypatch.setitem(projects._registry, "demo", p)
    st = on.user("GET", "/api/lead-autopilot/demo").json()["start"]
    assert (st["max_level"], st["per_day"]) == ("high", 1)
    assert "Aufwand unbekannt" in refused(on, big, complexity=None)
    on.cards.clear()
    assert ask(on, big, complexity="high").status_code == 200
    on.cards.clear()
    assert "schon 1 Starts" in refused(on, idea(title="Bravo leer"))


def test_without_the_record_nothing_starts(on):
    tid = idea()
    on.fail = True
    assert ask(on, tid).status_code == 502
    t = db.get_task(tid)
    assert (t["status"], t["mode"], t["self_started"]) == ("new", "simple", 0)
    on.fail = False
    assert autoclose.status()["start"]["today"] == 0
    assert ask(on, tid).status_code == 200      # and does not count


@pytest.mark.parametrize("what", ["switch", "task"])
def test_looks_again_after_the_record(on, monkeypatch, what):
    from agent_team.chat import web
    tid, posted = idea(), []

    async def forward(method, path, body=None):
        posted.append(body["title"])
        if len(posted) == 1:
            {"switch": lambda: autoclose.set_start(False), "task": lambda: db.close_task(tid, "x")}[what]()
        return {"seq": 1}
    monkeypatch.setattr(web, "_forward", forward)
    assert ask(on, tid).status_code == 409
    assert db.get_task(tid)["mode"] == "simple" and posted[1].startswith("Doch nicht gestartet")


def test_an_error_after_the_record_is_taken_back(on, monkeypatch):
    tid = idea()

    def broken(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(db, "request_plan", broken)
    with pytest.raises(RuntimeError):
        ask(on, tid)
    assert [c["title"].split(":")[0] for c, _ in on.cards] == ["Selbst gestartet", "Doch nicht gestartet"]
    assert db.get_task(tid)["proposed_at"] is None and autoclose.status()["start"]["today"] == 0


@pytest.mark.parametrize("how", ["stop", "close", "backlog", "delete", "done"])
def test_ending_one_switches_it_off(on, how):
    tid = idea()
    ask(on, tid)
    if how != "stop":
        sql("UPDATE tasks SET status=? WHERE id=?", "blocked" if how == "done" else "plan_ready", tid)
    method, path = ("DELETE", "") if how == "delete" else ("POST", f"/{how}")
    r = on.user(method, f"/p/demo/api/tasks/{tid}{path}")
    assert r.status_code in (200, 204), r.text
    s = autoclose.status()
    assert s["on"] is True and s["start"]["on"] is False and f"#{tid}" in s["start"]["note"]
    assert refused_after(on)


def refused_after(on):
    on.cards.clear()
    return refused(on, idea()) == "ausgeschaltet"


def test_what_does_not_switch_it_off(on):
    ours, other, finished = idea(title="Alpha kaputt"), idea(title="Bravo fehlt"), idea(title="Charlie leer")
    ask(on, ours), ask(on, finished)
    on.client.post(f"/p/demo/api/tasks/{ours}/stop")                 # an agent
    on.user("POST", f"/p/demo/api/tasks/{other}/close", {"reason": "x"})   # not started by it
    sql("UPDATE tasks SET status='done' WHERE id=?", finished)
    on.user("DELETE", f"/p/demo/api/tasks/{finished}")
    assert autoclose.status()["start"]["on"] is True


def test_satisfied_or_long_ended_is_no_reason(on):
    good, gone, again = idea(title="Alpha kaputt"), idea(title="Bravo fehlt"), idea(title="Charlie leer")
    for t in (good, gone):
        assert ask(on, t).status_code == 200
    sql("UPDATE tasks SET status='plan_ready' WHERE id=?", good)
    on.user("POST", f"/p/demo/api/tasks/{good}/done")
    sql("UPDATE tasks SET status='closed' WHERE id=?", gone)
    on.user("DELETE", f"/p/demo/api/tasks/{gone}")
    # started by it once, then reopened and started by the user: the user's
    sql("UPDATE tasks SET self_started=1 WHERE id=?", again)
    on.user("POST", f"/p/demo/api/tasks/{again}/plan", {})
    assert db.get_task(again)["self_started"] == 0
    on.user("POST", f"/p/demo/api/tasks/{again}/stop")
    assert autoclose.status()["start"]["on"] is True


def test_reopening_a_closed_task_switches_both_off(on):
    autoclose.record("closed", task=1)
    assert autoclose.reopened(1)
    s = autoclose.status()
    assert s["on"] is False and s["start"]["on"] is False


def test_never_builds_in_a_live_repo_without_a_click():
    stage = {"role": "implementation-engineer", "kind": "implement"}
    from agent_team.tasks import agent_roles
    live, plain = sorted(agent_roles.LIVE_BOT_REPOS)[0], "demo-monitoring"
    allows = lambda repo, own: db._autopilot_allows(  # noqa: E731
        {"autopilot": "full-bots", "repos": [repo], "self_started": own}, stage)
    assert allows(live, 0) and not allows(live, 1) and allows(plain, 1)


@pytest.mark.parametrize("own, status", [(1, 403), (0, 200)])
def test_no_agent_sets_a_live_stage_going_either(on, own, status):
    tid = idea(repos=["demo-swing"])
    db.request_plan(tid)
    sql("UPDATE tasks SET status='plan_ready', self_started=? WHERE id=?", own, tid)
    sql("INSERT INTO task_stages (task_id, seq, role, kind, goal, status, created_at, updated_at) "
        "VALUES (?, 1, 'implementation-engineer', 'implement', 'x', 'pending', '', '')", tid)
    url = f"/p/demo/api/tasks/{tid}/stages"
    assert on.client.post(f"{url}/next", json={"seq": 1}).status_code == status
    if own:
        assert on.user("POST", f"{url}/next", {"seq": 1}).status_code == 200
        sql("UPDATE tasks SET status='failed' WHERE id=?", tid)
        sql("UPDATE task_stages SET status='failed' WHERE task_id=?", tid)
        assert on.client.post(f"{url}/1/retry").status_code == 403
        assert on.user("POST", f"{url}/1/retry").status_code == 200



@pytest.mark.parametrize("text", ["Paid API plan", "Privacy policy text",
                                  "Terms of service", "Zahlung auslösen",
                                  "Überweisung anstoßen"])
def test_risky_words_in_english_and_german(on, text):
    assert "betrifft" in refused(on, idea(title=text))


@pytest.mark.parametrize("title,ahead", [
    ("Ab 7. Januar prüfen, ob das Heft da ist", True), ("Preise ab 30.12. falsch", False), ("Norma: Angebot ab 30.12. steht auf der Montagsseite, bitte prüfen", False),
    ("Nach dem 31.03.2027: Sicherungen weg", True), ("Vorschau fehlt: für den 28.12. kennt die App 41 Angebote", False), ("Lauf am 3.1.2027 ansehen", True),
    ("Am 27.12. heute", False), ("Fehler seit 17.12. im Log", False), ("Ausfall am 3. Januar 2026", False),
    ("Tag 31.2. gibt es nicht", False), ("99. 99. Unsinn", False), ("Python 3.12 und 7 Maile", False), ("Kein Datum", False), ("Stand 2027-01-07 ansehen", True), ("Stand 2026-12-01", False)])
def test_a_day_to_come_in_the_title(title, ahead):
    assert autostart._dated(title, today=dt.date(2026, 12, 27)) is ahead


def test_a_date_in_the_text_is_no_reason(on):
    day = dt.date.today() + dt.timedelta(days=2)
    assert ask(on, idea(details=f"Ab {day.day}.{day.month}. gewinnt die Konserve im Vergleich.")).status_code == 200


def test_dated_follow_up_waits(on):
    day = dt.date.today() + dt.timedelta(days=9)
    assert "später dran" in refused(on, idea(title=f"Ab {day.day}.{day.month}. nachsehen"))
