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


@pytest.mark.parametrize("path, body", [
    ("stages/next", {"seq": 2}), ("done", None), ("close", {"reason": "x"}), ("backlog", None), ("plan", {}),
    ("plan", {"note": "anders"}), ("apply", None)])
def test_every_way_out_ends_the_prediction(env, path, body):
    tid = ready()
    guess(env, tid, f"next:{tid}:2")
    r = env.user("POST", f"/p/demo/api/tasks/{tid}/{path}", body)
    assert r.status_code == 200, r.text
    assert answers()["open"] == 0 and answers()["same"] == int(path == "stages/next")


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
    "real money in the title": (lambda: asking(title="[RISK: live-strategy] Order"), {}, "echtes Geld"),
    "deletes, by its words": (lambda: asking(opts=["Alte Zeilen löschen", "x"]), {}, "Löschen"),
    "live data, by its words": (lambda: asking(question="Werte in die Live-DB schreiben?"), {}, "Live-Daten"),
    "legal, by its words": (lambda: asking(title="Datenschutz-Seite"), {}, "Rechtstexte"),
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
