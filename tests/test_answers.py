"""What a tap on an answer does: it sends its text to the stage, nothing else.

A stage once offered "the release stage may use docker exec there" and then
"whoever runs the proxy allows it". Both taps opened nothing, the stage was
refused again and asked the same once more. So: what only the user can do is
named as the user's job with its steps, its button says "Erledigt", and where
an answer still reads as if the tap opened something, the card says it does not.
"""

from __future__ import annotations

import json

import pytest

from agent_team.chat.server import Alert
from agent_team.tasks import answers, autoclose, db as tasks_db, decide, mirror, stage_result
from test_pipeline_backend import _stages, db, make_pipeline, plan_text, run_and_complete, stage_text  # noqa: F401
from test_task_chat import lead_project  # noqa: F401
from test_tasks_user_only import _asking, _finish_running, _pipeline, _result, _url, api  # noqa: F401

STEPS = "Auf dem Server im Ordner /srv/demo:\npython3 clean.py\nEs muss „0 Meldungen“ herauskommen."
OPENS = "Der Betreiber des Proxys erlaubt für diesen einen Lauf docker exec in demo-web"


def _parse(**body):
    return stage_result.parse_stage_result("# Stage result\n```json\n" + json.dumps(body) + "\n```")


# ---- the user's own steps ------------------------------------------------------

def test_steps_are_parsed_beside_their_option():
    r = _parse(verdict="needs_input", questions=["Q?"], options=["Von Hand", "", "Lassen"],
               option_details=["a", "b", "c"], option_steps=[STEPS, "zu nichts", ""])
    assert r.options == ["Von Hand", "Lassen"] and r.option_steps == [STEPS, ""] and r.option_details == ["a", "c"]
    assert _parse(verdict="needs_input", questions=["Q?"], options="Von Hand", option_steps=STEPS).option_steps == [STEPS]


@pytest.mark.parametrize("steps", [None, 7, {"a": 1}, ["einer"], ["a", "b", "c"], ["", None]])
def test_steps_that_do_not_fit_are_dropped_not_shifted(steps):
    assert _parse(verdict="needs_input", questions=["Q?"], options=["A", "B"], option_steps=steps).option_steps == []


def test_steps_written_as_lines_or_fields_are_kept():
    lines = _parse(verdict="needs_input", questions=["Q?"], options=["A", "B"], option_steps=[["cd /srv/demo", "make x"], {"wo": "Server", "befehl": ["ls"]}])
    assert lines.option_steps == ["cd /srv/demo\nmake x", "Server\nls"]


def test_steps_nobody_can_place_stand_in_the_background():
    """A list of the wrong length: the button must not say "Erledigt", but the commands are not lost either."""
    r = _parse(verdict="needs_input", questions=["Q?"], options=["A", "B"], option_steps=["make x"], background="Lage.")
    assert r.option_steps == [] and r.steps_lost and r.background.startswith("Lage.\n") and "make x" in r.background
    fine = _parse(verdict="needs_input", questions=["Q?"], options=["A", "B"], option_steps=["", "keine"], background="Lage.")
    assert not fine.steps_lost and fine.background == "Lage."


@pytest.mark.parametrize("nothing", ["-", "keine", "Keine Schritte nötig.", "nichts zu tun", "—", "Nicht nötig", "(keine)",
                                     "Du musst nichts tun.", "Keine Aktion nötig"])
def test_a_written_out_nothing_is_no_step(nothing):
    assert _parse(verdict="needs_input", questions=["Q?"], options=["A", "B"], option_steps=[STEPS, nothing]).option_steps == [STEPS, ""]


def test_the_card_gives_the_user_the_steps_and_a_done_button(api, lead_project):  # noqa: F811
    tid = _pipeline(["quant"])
    _asking(tid, options=["Du räumst auf", "So lassen"], option_details=["Danach geht es weiter.", "Nichts passiert."],
            option_steps=[STEPS, ""], background="Es geht um alte Meldungen.")
    task, stages = tasks_db.get_task(tid), tasks_db.list_stages(tid)
    text = mirror.question_text(task, stages[0])
    first, second = text.split("2. So lassen")
    assert f"{mirror.YOUR_JOB}\n{STEPS}" in first and mirror.YOUR_JOB not in second
    labels = [a["label"] for a in mirror.available_actions(task, stages)]
    assert labels[:2] == ["1. Erledigt, weiter", "2. So lassen"]
    both = [{**stages[0], "option_steps": [STEPS, STEPS]}, *stages[1:]]
    assert [a["label"] for a in mirror.available_actions(task, both)][:2] == ["1. Erledigt: Du räumst auf", "2. Erledigt: So lassen"]


def test_the_done_button_tells_the_stage_that_it_was_done(api):  # noqa: F811
    user, _ = api
    tid = _pipeline(["quant"])
    s = _asking(tid, options=["Du räumst auf", "So lassen"], option_steps=[STEPS, ""])
    assert user.post(_url(tid, "/stages/1/answer-option"), json={"index": 0, "attempt": s["attempt"]}).status_code == 200
    got = tasks_db.get_stage(tid, 1)["pending_answer"]
    assert got.startswith(f"{answers.USER_DECISION} Du räumst auf\n") and answers.DONE in got and got.endswith(STEPS)


def test_another_answer_says_nothing_about_steps(api):  # noqa: F811
    user, _ = api
    tid = _pipeline(["quant"])
    s = _asking(tid, options=["Du räumst auf", "So lassen"], option_steps=[STEPS, ""])
    user.post(_url(tid, "/stages/1/answer-option"), json={"index": 1, "attempt": s["attempt"]})
    assert tasks_db.get_stage(tid, 1)["pending_answer"] == f"{answers.USER_DECISION} So lassen"


def test_the_lead_never_says_that_the_user_has_done_it(api):  # noqa: F811
    tid = _pipeline(["quant"])
    _asking(tid, options=["Du räumst auf", "So lassen"], option_steps=[STEPS, ""])
    got = [c["label"] for c in decide.choices(tasks_db.get_task(tid), tasks_db.list_stages(tid))]
    assert "So lassen" in got and "Du räumst auf" not in got


def test_a_new_question_has_none_of_the_old_steps(api):  # noqa: F811
    user, _ = api
    tid = _pipeline(["quant"])
    s = _asking(tid, options=["A", "B"], option_steps=[STEPS, ""])
    user.post(_url(tid, "/stages/1/answer-option"), json={"index": 1, "attempt": s["attempt"]})
    _finish_running(tid, _result("needs_input", questions=["C oder D?"], options=["C", "D"]))
    assert tasks_db.get_stage(tid, 1)["option_steps"] == []


def test_steps_too_fit_the_chat_service(lead_project):  # noqa: F811
    big = "Wort und noch eins. " * 2000
    s = {"seq": 4, "role": "quant", "status": "awaiting_input", "attempt": 1, "questions": [big, big], "options": [big] * 4,
         "option_details": [big] * 4, "option_steps": [big] * 4, "background": big}
    task = {"id": 9, "title": big, "status": "awaiting_input", "paused_reason": None}
    card = mirror.changes(task, [s], {"status": "running", "paused": "", "stages": {}})[-1]
    Alert(**card)
    assert card["text"].count(mirror.YOUR_JOB) == 4


# ---- answers that promise what no tap does -------------------------------------

@pytest.mark.parametrize("text", [
    OPENS,
    "Für genau diesen Lauf wird der Stufe ein docker exec in demo-web erlaubt",
    "Der demo-Betreiber führt das Skript selbst aus",
    "Ich gebe im docker-proxy den Ordner /srv/backup frei",
    "Mount-Pfad in die Erlaubnisliste des Proxys aufnehmen, danach deploye ich",
    "Ich gebe die Befehle in den Berechtigungseinstellungen frei",
    "Der Lead im Chat erstellt demo-web neu, danach prüft die Stufe",
    "Der Host-Operator rollt es aus",
])
def test_the_card_says_that_the_tap_opens_nothing(db, text):  # noqa: F811
    task, _ = make_pipeline(db, ["quant"])
    db.request_next_stage(task["id"])
    db.complete_stage(task["id"], 1, 1, _result("needs_input", questions=["Q?"], options=[text, "So lassen"],
                                                option_details=["Dann geht es weiter.", "Nichts passiert."]))
    s = _stages(db, task["id"])[1]
    assert s["option_details"] == [f"{answers.NOTHING_OPENS}\nDann geht es weiter.", "Nichts passiert."]
    assert s["options"] == [text, "So lassen"]


def test_a_long_detail_does_not_push_the_note_off_the_card(db):  # noqa: F811
    task, _ = make_pipeline(db, ["quant"])
    db.request_next_stage(task["id"])
    db.complete_stage(task["id"], 1, 1, _result("needs_input", questions=["Q?"], options=[OPENS], option_details=["Wort " * 190]))
    assert answers.NOTHING_OPENS in mirror.question_text(db.get_task(task["id"]), _stages(db, task["id"])[1])


def test_without_details_the_note_stands_alone(db):  # noqa: F811
    task, _ = make_pipeline(db, ["quant"])
    db.request_next_stage(task["id"])
    db.complete_stage(task["id"], 1, 1, _result("needs_input", questions=["Q?"], options=["So lassen", OPENS]))
    s = _stages(db, task["id"])[1]
    assert s["option_details"] == ["", answers.NOTHING_OPENS] and not s["explained"]


@pytest.mark.parametrize("text", [
    "Löschen freigeben: die Stufe löscht den Balken und prüft danach",
    "Die Stufe darf beide Container selbst neu bauen",
    "Kein Live-Check, der Deploy gilt über Health und die Tests als geprüft",
    "Abo abschließen (kostet Geld), Zugangsdaten in .env",
    "Erst nach deiner Freigabe ausrollen",
    "Anhalten – ich repariere den Ausgangsstand selbst",
    "run-suite.sh bekommt einen Mount nur zum Lesen, die Tests bleiben unverändert",
    "Nur der Admin sieht die neue Seite", "Eigene Seite /admin/feedback anlegen", "Beim Login darf man die E-Mail weglassen",
    "Den Betreiber-Namen ins Impressum eintragen",
    stage_result.RETEST_OPTION, stage_result.WAIT_OPTION_NOW, stage_result.WAIT_OPTION_NEW_TIME,
])
def test_consent_to_what_the_stage_can_do_gets_no_note(text):
    assert not answers.opens_nothing(text)


def test_no_note_where_the_steps_are_the_users(db):  # noqa: F811
    task, _ = make_pipeline(db, ["quant"])
    db.request_next_stage(task["id"])
    db.complete_stage(task["id"], 1, 1, _result("needs_input", questions=["Q?"], options=[OPENS], option_steps=[STEPS],
                                                option_details=["d"]))
    assert _stages(db, task["id"])[1]["option_details"] == ["d"]


@pytest.mark.parametrize("text", [
    OPENS, "Ich führe squash.sh selbst aus", "Ich (User) führe auf dem Host aus: demo.sh", "Du legst den Schlüssel in .env ab",
    "Task anhalten, bis ein Mensch die Testläufe auf dem Host prüft", "Ja, jetzt freigeben: nacheinander umstellen",
    "Nur committen: Ich committe die Teile"])
def test_the_stage_is_asked_who_does_it(text):
    assert answers.unclear(["So lassen", text], []) == [1]
    assert answers.unclear(["So lassen", text], ["", STEPS]) == []


@pytest.mark.parametrize("text", ["Beide Spalten", "Nur die neuen Zeilen nachladen", "Nicht ausrollen, der Task bleibt offen",
                                  "Die Stufe setzt das Datum und deployt", "Endgültig verwerfen"])
def test_plain_answers_are_left_alone(text):
    assert answers.unclear([text], []) == []


# ---- steps that no stage can do ------------------------------------------------

FOUND = {"id": "U-1", "severity": "low", "by_user": True, "text": STEPS}


def _planned(db, *steps, roles=("implementation-engineer", "integration-ops")):  # noqa: F811
    t = db.create_task("t", "details", 2, ["demo-monitoring"])
    db.request_plan(t["id"])
    body = json.loads(plan_text([{"role": r, "goal": "g"} for r in roles]).split("```json\n")[1].split("\n```")[0])
    db.complete_plan(t["id"], "# Plan\n```json\n" + json.dumps({**body, "user_steps": list(steps)}) + "\n```")
    return t["id"]


def test_the_plan_names_them_and_every_card_shows_them(db, lead_project):  # noqa: F811
    tid = _planned(db, STEPS)
    task, stages = db.get_task(tid), db.list_stages(tid)
    assert task["plan"]["user_steps"] == [STEPS]
    plan = mirror.changes(task, stages, None)[0]
    assert plan["title"].startswith("Plan für") and mirror.NO_STAGE in plan["text"] and STEPS in plan["text"]
    before = mirror.snapshot(task, stages)
    run_and_complete(db, tid)
    run_and_complete(db, tid)
    card = mirror.changes(db.get_task(tid), db.list_stages(tid), {**before, "status": "running"})[-1]
    assert card["title"].startswith("🔐") and STEPS in card["text"]
    done = mirror.done_card({**db.get_task(tid), "status": "done"}, db.list_stages(tid))
    assert mirror.NO_STAGE in done["text"] and STEPS in done["text"]


def test_a_new_plan_keeps_them_unless_it_says_otherwise(db):  # noqa: F811
    tid = _planned(db, STEPS)
    db.update_plan(tid, [{"role": "implementation-engineer", "goal": "g"}])
    assert db.get_task(tid)["plan"]["user_steps"] == [STEPS]
    db.request_plan(tid)
    db.complete_plan(tid, plan_text([{"role": "implementation-engineer", "goal": "g"}]))
    assert db.get_task(tid)["plan"]["user_steps"] == [STEPS]


def test_a_planner_that_only_repairs_does_not_erase_them(db):  # noqa: F811
    """"user_steps": [] is what the contract shows; after a failed check it means "nothing new"."""
    tid = _planned(db, STEPS, roles=("implementation-engineer",))
    run_and_complete(db, tid)
    run_and_complete(db, tid, "fail")
    assert db.get_task(tid)["status"] == "planning"
    again = json.loads(plan_text([{"role": "implementation-engineer", "goal": "g"}]).split("```json\n")[1].split("\n```")[0])
    db.complete_plan(tid, "# Plan\n```json\n" + json.dumps({**again, "user_steps": []}) + "\n```")
    assert db.get_task(tid)["plan"]["user_steps"] == [STEPS]
    db.request_plan(tid)
    db.complete_plan(tid, "# Plan\n```json\n" + json.dumps({**again, "user_steps": [["cd /x", "neu"]]}) + "\n```")
    assert db.get_task(tid)["plan"]["user_steps"] == ["cd /x\nneu"]


def test_an_old_plan_has_none(db):  # noqa: F811
    task, _ = make_pipeline(db, ["quant"])
    assert task["plan"]["user_steps"] == []


def test_a_stage_hands_one_to_the_user(db, lead_project):  # noqa: F811
    task, _ = make_pipeline(db, ["implementation-engineer", "integration-ops"])
    tid = task["id"]
    db.request_next_stage(tid)
    db.complete_stage(tid, 1, 1, stage_text(findings=[FOUND]))
    stages = db.list_stages(tid)
    assert stages[0]["findings"][0]["by_user"] is True
    assert stage_result.user_steps(db.get_task(tid), stages) == [STEPS]
    done = {**db.get_task(tid), "status": "done"}
    assert STEPS in mirror.done_card(done, stages)["text"]
    assert autoclose.USER_STEP in autoclose.refusals(done, stages, {"decision": [], "check_later": [], "leftover": []})


def test_a_step_of_the_user_named_again_is_no_loop(db):  # noqa: F811
    task, _ = make_pipeline(db, ["quant"])
    runs = [{"role": "reviewer", "status": "done", "seq": i, "verdict": "fail", "findings": [{**FOUND, "severity": "high"}]} for i in (1, 2)]
    stage = {"role": "reviewer", "seq": 3}
    assert db._stuck_findings(stage, [{**FOUND, "severity": "high"}], runs) == []
    assert db._stuck_findings(stage, [{**FOUND, "severity": "high", "by_user": False}], runs) == ["U-1"]


def test_what_was_settled_or_named_twice_is_shown_once_or_not():
    stages = [{"seq": 1, "status": "done", "findings": [FOUND, {**FOUND, "id": "U-2", "text": "zweiter Schritt"}]},
              {"seq": 2, "status": "done", "findings": [{**FOUND, "id": "U-2", "resolved": True}]}]
    assert stage_result.user_steps({"plan": {"user_steps": [STEPS]}}, stages) == [STEPS]
    assert stage_result.user_steps({}, []) == []


def test_steps_without_an_id_do_not_replace_each_other():
    """"F-1" is the first finding of every stage that gives no ids: the user's step must not vanish behind another."""
    def stage(seq, **finding):
        return {"seq": seq, "status": "done", "findings": _parse(verdict="pass", findings=[finding]).findings}
    stages = [stage(1, by_user=True, text="erster"), stage(2, by_user=True, text="zweiter"), stage(3, text="anderes", resolved=True)]
    assert stage_result.user_steps({}, stages) == ["erster", "zweiter"]


def test_no_card_speaks_of_steps_when_there_are_none(db, lead_project):  # noqa: F811
    task, _ = make_pipeline(db, ["quant"])
    run_and_complete(db, task["id"])
    t, stages = db.get_task(task["id"]), db.list_stages(task["id"])
    assert mirror.NO_STAGE not in mirror.done_card({**t, "status": "done"}, stages)["text"]
    assert autoclose.USER_STEP not in autoclose.refusals({**t, "status": "done"}, stages, {})
