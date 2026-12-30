"""Trial of the lead autopilot's decisions: recorded, compared, never carried out."""

from __future__ import annotations

import json

import pytest

from agent_team import projects
from agent_team.tasks import autoclose, db, decide
from test_autoclose import env, finished, iso, sql, stage, state  # noqa: F401

OPTS = ["Beide Spalten behalten", "Nur die neue Spalte"]


def asking(title="Export repariert", role="implementation-engineer", opts=OPTS, question="Welche Spalten?"):
    tid = finished(title=title)
    sql("UPDATE tasks SET status='awaiting_input' WHERE id=?", tid)
    stage(tid, 1, status="awaiting_input", role=role, attempt=1, questions_json=json.dumps([question]),
          options_json=json.dumps(opts))
    stage(tid, 2, status="pending")
    stage(tid, 3, status="pending")
    return tid


def ready(role="reviewer"):
    tid = finished()
    sql("UPDATE tasks SET status='plan_ready' WHERE id=?", tid)
    stage(tid, 2, status="pending", role=role)
    stage(tid, 3, status="pending")
    return tid


def guess(env, tid, data, **over):  # noqa: F811
    body = {"data": data, "why": "Geprüft.", "touches": [], "updated_at": db.get_task(tid)["updated_at"], **over}
    return env.client.post(f"/p/demo/api/tasks/{tid}/would_answer", json=body)


def answers():
    return autoclose.status()["answers"]


@pytest.mark.parametrize("on", [True, False])
def test_a_prediction_changes_nothing(env, on):
    autoclose.set_on(on)
    tid = asking()
    before = (db.get_task(tid), db.list_stages(tid))
    r = guess(env, tid, f"opt:{tid}:1:1:0")
    assert r.json()["line"] == "Autopilot hätte geantwortet: „Beide Spalten behalten“, weil: Geprüft."
    assert (db.get_task(tid), db.list_stages(tid)) == before and not env.cards
    assert not (projects.current().control_dir / "worktrees" / f"{tid}.apply").exists()
    assert answers()["open"] == 1 and answers()["log"][0]["did"] is None


@pytest.mark.parametrize("index, same", [(0, True), (1, False)])
def test_the_users_option_is_compared(env, index, same):
    tid = asking()
    guess(env, tid, f"opt:{tid}:1:1:0")
    r = env.user("POST", f"/p/demo/api/tasks/{tid}/stages/1/answer-option", {"index": index, "attempt": 1})
    assert r.status_code == 200, r.text
    a = answers()
    assert (a["same"], a["different"], a["open"]) == (int(same), int(not same), 0)
    assert a["log"][0]["did"] == OPTS[index] and a["log"][0]["same"] is same


def test_own_words_are_for_the_user_to_compare(env):
    tid = asking()
    guess(env, tid, f"own:{tid}:1:1", text="Beide")
    env.user("POST", f"/p/demo/api/tasks/{tid}/stages/1/answer", {"text": "Beide behalten"})
    a = answers()
    assert a["unclear"] == 1 and not a["same"] and not a["different"]
    assert (a["log"][0]["guess"], a["log"][0]["did"]) == ("Eigene Antwort schreiben: Beide", "Beide behalten")


def test_next_stage_and_another_way(env):
    a, b = ready(), ready()
    for t in (a, b):
        assert guess(env, t, f"next:{t}:2").status_code == 200
    assert env.user("POST", f"/p/demo/api/tasks/{a}/stages/next", {"seq": 2}).status_code == 200
    assert env.user("POST", f"/p/demo/api/tasks/{b}/done").status_code == 200
    s = answers()
    assert (s["same"], s["different"]) == (1, 1)


def failed(role="implementation-engineer"):
    tid = finished()
    sql("UPDATE tasks SET status='failed' WHERE id=?", tid)
    stage(tid, 2, status="failed", role=role, attempt=1)
    stage(tid, 3, status="pending")
    return tid


def blocked():
    tid = ready()
    sql("UPDATE tasks SET status='blocked' WHERE id=?", tid)
    return tid


def at_the_limit():
    tid = blocked()
    sql("UPDATE tasks SET stop_reason='max_stages exceeded' WHERE id=?", tid)
    return tid


# Every way the user can move a stopped task on: (state, guess, method, path, body, the same?)
WAYS = {
    "next": (ready, "next:{}:2", "POST", "/stages/next", {"seq": 2}, True),
    "done": (ready, "next:{}:2", "POST", "/done", None, False),
    "close": (ready, "next:{}:2", "POST", "/close", {"reason": "x"}, False),
    "backlog": (ready, "next:{}:2", "POST", "/backlog", None, False),
    "apply": (ready, "next:{}:2", "POST", "/apply", None, False),
    "skip": (failed, "retry:{}:2", "POST", "/stages/2/skip", None, False),
    "retry": (failed, "retry:{}:2", "POST", "/stages/2/retry", None, True),
    "resume": (blocked, "resume:{}", "POST", "/resume", None, True),
    "stop": (asking, "opt:{}:1:1:0", "POST", "/stop", None, False),
    "reopen": (failed, "retry:{}:2", "POST", "/reopen", None, False),
    "delete": (failed, "retry:{}:2", "DELETE", "", None, False),
    "replan": (ready, "replan:{}", "POST", "/plan", {}, True),
    "replan, hint": (ready, "replan:{}", "POST", "/plan", {"note": "anders"}, None),
    "replan, more stages": (at_the_limit, "replan:{}", "POST", "/plan", {"more_stages": 5}, False),
    "plan edited": (ready, "next:{}:2", "PUT", "/plan",
                    {"stages": [{"role": "implementation-engineer", "goal": "anders"}]}, False),
}


@pytest.mark.parametrize("way", WAYS)
def test_every_way_out_of_the_user_is_compared(env, way):
    make, data, method, path, body, same = WAYS[way]
    tid = make()
    assert "hätte geantwortet" in guess(env, tid, data.format(tid)).json()["line"]
    r = env.user(method, f"/p/demo/api/tasks/{tid}{path}", body)
    assert r.status_code in (200, 204), r.text
    a = answers()
    assert (a["open"], a["void"], len(a["log"])) == (0, 0, 1) and a["log"][0]["same"] is same


@pytest.mark.parametrize("way", ["next", "done", "backlog", "stop", "retry"])
def test_an_agents_step_never_counts(env, way):
    make, data, method, path, body, _ = WAYS[way]
    tid = make()
    guess(env, tid, data.format(tid))
    r = env.client.request(method, f"/p/demo/api/tasks/{tid}{path}", json=body)
    assert r.status_code == 200, r.text
    a = answers()
    assert (a["same"], a["different"], a["unclear"], a["open"], a["void"]) == (0, 0, 0, 0, 1)


def test_a_later_stop_is_not_held_against_the_guess(env):
    tid = failed()
    guess(env, tid, f"retry:{tid}:2")
    # repeated by the app itself, done, the next stop is the user's
    sql("UPDATE tasks SET status='plan_ready' WHERE id=?", tid)
    sql("UPDATE task_stages SET status='done', attempt=2 WHERE task_id=? AND seq=2", tid)
    assert env.user("POST", f"/p/demo/api/tasks/{tid}/stages/next", {"seq": 3}).status_code == 200
    a = answers()
    assert (a["different"], a["void"], a["log"]) == (0, 1, [])


def test_a_guess_taken_back_is_gone(env):
    a, b = asking(), asking()
    for t in (a, b):
        guess(env, t, f"opt:{t}:1:1:0")
    assert guess(env, a, "").json()["line"] == ""
    guess(env, b, f"opt:{b}:1:1:0", touches=["money"])
    for t in (a, b):
        env.user("POST", f"/p/demo/api/tasks/{t}/stages/1/answer-option", {"index": 1, "attempt": 1})
    s = answers()
    assert (s["different"], s["open"], s["void"], s["left"], s["log"]) == (0, 0, 0, 1, [])


def test_a_hint_in_the_tasks_text_makes_a_replan_unclear(env):
    tid = ready()
    guess(env, tid, f"replan:{tid}")
    sql("UPDATE tasks SET details='Bitte anders' WHERE id=?", tid)
    env.user("POST", f"/p/demo/api/tasks/{tid}/plan", {})
    assert answers()["unclear"] == 1


def test_a_release_after_an_old_failure_is_never_offered(env):
    tid = finished()
    sql("UPDATE tasks SET status='plan_ready' WHERE id=?", tid)
    sql("UPDATE task_stages SET status='failed' WHERE task_id=? AND seq=1", tid)
    stage(tid, 2, status="done")
    stage(tid, 3, status="pending", role="integration-ops")
    row = next(r for r in env.client.get("/p/demo/api/tasks/closeout").json() if r["id"] == tid)
    assert row["choices"] == []
    assert "dir überlassen, weil: Rollout" in guess(env, tid, f"next:{tid}:3").json()["line"]


def test_an_old_failed_release_does_not_block_the_rest(env):
    tid = ready()
    sql("UPDATE task_stages SET status='failed', role='integration-ops' WHERE task_id=? AND seq=1", tid)
    sql("UPDATE task_stages SET status='done' WHERE task_id=? AND seq=2", tid)
    sql("UPDATE task_stages SET role='reviewer' WHERE task_id=? AND seq=3", tid)
    row = next(r for r in env.client.get("/p/demo/api/tasks/closeout").json() if r["id"] == tid)
    assert f"next:{tid}:3" in [c["data"] for c in row["choices"]]


@pytest.mark.parametrize("where", ["goal", "stop_reason", "error", "why"])
def test_the_words_around_the_button_count_too(env, where):
    tid, risky = ready(), "Alte Zeilen in der Live-DB löschen"
    if where == "goal":
        sql("UPDATE task_stages SET goal=? WHERE task_id=? AND seq=2", risky, tid)
    elif where != "why":
        sql(f"UPDATE tasks SET {where}=? WHERE id=?", risky, tid)
    line = guess(env, tid, f"next:{tid}:2", **({"why": risky} if where == "why" else {})).json()["line"]
    assert "dir überlassen, weil: betrifft: Live-Daten, Löschen" in line


def test_only_the_first_step_counts_and_only_after_a_prediction(env):
    tid = ready()
    env.user("POST", f"/p/demo/api/tasks/{tid}/apply")
    assert not [r for r in autoclose.audit() if r["event"] == "user_step"]
    guess(env, tid, f"apply:{tid}")
    state(tid, pending=True)
    guess(env, tid, f"next:{tid}:2")
    env.user("POST", f"/p/demo/api/tasks/{tid}/apply")
    env.user("POST", f"/p/demo/api/tasks/{tid}/stages/next", {"seq": 2})
    assert answers()["different"] == 1 and len(answers()["log"]) == 1


def test_a_failed_tap_is_no_step(env):
    tid = ready()
    guess(env, tid, f"next:{tid}:2")
    assert env.user("POST", f"/p/demo/api/tasks/{tid}/stages/next", {"seq": 3}).status_code == 409
    assert answers()["open"] == 1


YOURS = {
    "release": (lambda: asking(role="integration-ops"), {}, "Rollout"),
    "real money in the title": (lambda: asking(title="Live-Strategie: Order"), {}, "echtes Geld"),
    "deletes, by its words": (lambda: asking(opts=["Alte Zeilen löschen", "x"]), {}, "Löschen"),
    "live data, by its words": (lambda: asking(question="Werte in die Live-DB schreiben?"), {}, "Live-Daten"),
    "legal, by its words": (lambda: asking(title="Datenschutz-Seite"), {}, "Rechtliches"),
    "publishes": (lambda: asking(opts=["Auf GitHub pushen", "x"]), {}, "Veröffentlichen"),
    "the lead says so": (asking, {"touches": ["money"]}, "echtes Geld"),
    "unknown word": (asking, {"touches": ["x"]}, "unklar"),
    "no such button": (asking, {"data": "opt:1:1:1:7"}, "gibt es hier nicht"),
    "gives something up": (asking, {"data": "stop"}, "gibt es hier nicht"),
    "no text": (asking, {"data": "own"}, "keinen Text"),
}


@pytest.mark.parametrize("name", YOURS)
def test_stays_with_the_user(env, name):
    make, over, why = YOURS[name]
    tid = make()
    data = over.pop("data", None) if (over := dict(over)) else None
    data = {"stop": f"stop:{tid}", "own": f"own:{tid}:1:1", None: f"opt:{tid}:1:1:0"}.get(data, data)
    line = guess(env, tid, data, **over).json()["line"]
    assert line.startswith("Autopilot hätte das dir überlassen") and why in line
    assert answers()["left"] == 1 and not answers()["log"]


def test_live_repo_and_release_offer_nothing_to_predict(env):
    live, release, plain = asking(), ready("integration-ops"), asking()
    sql("UPDATE tasks SET repos_json='[\"demo-swing\"]' WHERE id=?", live)
    rows = {r["id"]: r for r in env.client.get("/p/demo/api/tasks/closeout").json()}
    assert rows[live]["choices"] == [] and rows[release]["choices"] == []
    assert [c["label"] for c in rows[plain]["choices"]] == [*OPTS, "Eigene Antwort schreiben"]
    assert rows[plain]["questions"] == "Welche Spalten?"


def test_a_task_that_moved_on(env):
    tid = asking()
    assert guess(env, tid, f"opt:{tid}:1:1:0", updated_at=iso(9)).status_code == 409
    assert guess(env, tid, f"opt:{tid}:1:1:0", touches=None).status_code == 422
    assert guess(env, tid, f"opt:{tid}:1:1:0", why=" ").status_code == 422
    assert answers()["log"] == []


def test_a_broken_record_does_not_stop_the_tap(env, monkeypatch):
    tid = ready()
    monkeypatch.setattr(autoclose, "audit", lambda: 1 / 0)
    assert env.user("POST", f"/p/demo/api/tasks/{tid}/stages/next", {"seq": 2}).status_code == 200


def test_the_words_of_ordinary_answers_are_let_through():
    import re
    for text in ("Produktgruppe behalten", "Stufe erneut versuchen, Docker läuft wieder", "Ja, die neue Spalte",
                 "Lebendgewicht zählt", "main zuerst in den Task-Branch mergen"):
        assert not [n for n, rx in decide._WORDS if re.search(rx, text, re.I)], text


@pytest.mark.parametrize("what, texts", [
    ("echtes Geld", ["echtes Geld einsetzen", "Mit echtem Geld starten", "Live-Konto nehmen", "Strategie live schalten",
                     "Position verkaufen", "Order jetzt senden"]),
    ("Löschen", ["Alte Zeilen entfernen", "Tabelle leeren", "Alte Daten bereinigen", "loeschen"]),
    ("Live-Daten", ["Bestehende Werte überschreiben", "In die echte Tabelle schreiben"]),
    ("Rollout", ["Dienst neu starten", "Neustart des Dienstes", "In Produktion nehmen", "Auf dem Server einspielen"]),
    ("Rechtliches", ["AGBs anpassen", "Vertragstext ändern", "Widerrufsbelehrung", "DSGVO-Hinweis"]),
    ("Zugangsdaten", ["Tokens erneuern", "Zugangstoken lesen", "Schlüssel in .env", "Zugriffsschlüssel"]),
    ("Veröffentlichen", ["Pull Request öffnen", "Paket hochladen", "Mail an Kunden senden"])])
def test_the_net_catches_ordinary_phrases(what, texts):
    import re
    rx = dict(decide._WORDS)[what]
    assert not [t for t in texts if not re.search(rx, t, re.I)]
