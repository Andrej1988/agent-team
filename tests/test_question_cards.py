"""Question cards: whoever answers did not follow the task, so the card says
what it is about, what every answer does and what happens without one. Plus
the wait limit's "Weiter warten", which starts no agent."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from agent_team import inbox, projects
from agent_team.chat.server import Alert
from agent_team.tasks import decide, mirror, stage_result
from test_pipeline_backend import _at, _stages, _waiting, db, make_pipeline, wait_text  # noqa: F401
from test_task_chat import lead_project  # noqa: F401
from test_tasks_user_only import _asking, _decisions, _pipeline, _url, api  # noqa: F401

RELOAD = ("Der Import läuft: 120 von 200 Dateien sind fertig, etwa 5 Minuten je Datei. "
          "Ende voraussichtlich gegen 03:00.")


def _result(**body):
    return stage_result.parse_stage_result("# Stage result\n```json\n" + json.dumps(body) + "\n```")


def _limit(db, monkeypatch):  # noqa: F811
    """A stage whose 6th wait in a row became a question. -> (tid, seq, until)"""
    tid, seq = _waiting(db, monkeypatch)
    now = datetime(2026, 12, 15, 22, 10, tzinfo=db.BERLIN)
    for _ in range(db.WAIT_MAX_IN_A_ROW):
        _at(db, monkeypatch, now)
        assert db.wake_waiting() == [tid]
        now += timedelta(hours=1)
        db.complete_stage(tid, seq, _stages(db, tid)[seq]["attempt"], wait_text(now.isoformat(), RELOAD))
    return tid, seq, now


def _card(db, tid, seq, before=("running", "")):  # noqa: F811
    task, stages = db.get_task(tid), db.list_stages(tid)
    old = mirror.snapshot(task, stages)
    old["stages"][str(seq)] = list(before)
    old["question"] = None
    return mirror.changes(task, stages, old)[0]


# ---- the wait limit ----------------------------------------------------------

def test_wait_limit_card_explains_and_offers_to_keep_waiting(db, monkeypatch):  # noqa: F811
    tid, seq, until = _limit(db, monkeypatch)
    s = _stages(db, tid)[seq]
    assert db.get_task(tid)["status"] == "awaiting_input" and s["verdict"] == "needs_input"
    assert s["options"] == ["Weiter warten bis 16.12.2026 03:10", db.WAIT_OPTION_NOW]
    assert s["keep_waiting"] == {"index": 0, "until": until.isoformat(timespec="seconds")} and s["explained"]
    text = _card(db, tid, seq)["text"]
    for part in (RELOAD, "bis 16.12.2026 03:10 Uhr", "5-mal hintereinander", "Ohne Antwort bleibt die Stufe stehen",
                 *s["options"], *s["option_details"]):
        assert part in text, part
    assert len(s["option_details"]) == 2 and all(s["option_details"])


def test_a_wait_too_far_ahead_says_so(db, monkeypatch):  # noqa: F811
    tid, seq = _waiting(db, monkeypatch, "2026-12-24T10:00")
    s = _stages(db, tid)[seq]
    assert "mehr als 7 Tage" in s["background"] and "hintereinander gewartet" not in s["background"]
    db.keep_waiting(tid, seq, s["attempt"])
    assert db.get_task(tid)["paused_reason"].startswith("Wartet bis 24.12. 10:00")


def test_keep_waiting_parks_without_an_agent_and_allows_five_more(db, monkeypatch):  # noqa: F811
    tid, seq, until = _limit(db, monkeypatch)
    asked = _stages(db, tid)[seq]
    _at(db, monkeypatch, until - timedelta(minutes=30))
    task = db.keep_waiting(tid, seq, asked["attempt"])
    s = _stages(db, tid)[seq]
    assert task["status"] == "plan_ready" and task["paused_reason"].startswith("Wartet bis 16.12. 03:10")
    assert s["status"] == "awaiting_input" and s["verdict"] == "wait" and s["pending_answer"] is None
    assert s["options"] == [db.WAIT_OPTION_NOW] and s["keep_waiting"] is None and s["wait_count"] == 0
    assert s["attempt"] == asked["attempt"] + 1
    with pytest.raises(db.TransitionError, match="überholt"):       # the old card
        db.keep_waiting(tid, seq, asked["attempt"])
    with pytest.raises(db.TransitionError, match="Zeitpunkt"):      # parked: nothing to keep
        db.keep_waiting(tid, seq, s["attempt"])
    card = _card(db, tid, seq, ("awaiting_input", "needs_input"))
    assert "wartet bis 16.12. um 03:10" in card["title"] and RELOAD in card["text"]
    now = until
    for _ in range(db.WAIT_MAX_IN_A_ROW):
        _at(db, monkeypatch, now)
        assert db.wake_waiting() == [tid]
        now += timedelta(hours=1)
        db.complete_stage(tid, seq, _stages(db, tid)[seq]["attempt"], wait_text(now.isoformat()))
        assert db.get_task(tid)["status"] == "plan_ready"
    _at(db, monkeypatch, now)
    db.wake_waiting()
    db.complete_stage(tid, seq, _stages(db, tid)[seq]["attempt"], wait_text((now + timedelta(hours=1)).isoformat()))
    assert db.get_task(tid)["status"] == "awaiting_input"


def test_keep_waiting_after_the_time_goes_on_at_once(db, monkeypatch):  # noqa: F811
    tid, seq, until = _limit(db, monkeypatch)
    _at(db, monkeypatch, until + timedelta(days=2))
    assert db.keep_waiting(tid, seq)["status"] == "running"
    s = _stages(db, tid)[seq]
    assert s["pending_answer"].startswith(stage_result.WAIT_OVER_MARK) and s["wait_count"] == 0


def test_keep_waiting_is_the_users_tap_and_recorded(api, monkeypatch):  # noqa: F811
    from agent_team.tasks import db as tasks_db
    user, agent = api
    tid, seq, until = _limit(tasks_db, monkeypatch)
    _at(tasks_db, monkeypatch, until - timedelta(minutes=5))
    old = tasks_db.get_stage(tid, seq)["attempt"]
    url, body = _url(tid, f"/stages/{seq}/answer-option"), {"index": 0, "attempt": old}
    assert agent.post(url, json=body).status_code == 403
    r = user.post(url, json=body)
    assert r.status_code == 200 and r.json()["status"] == "plan_ready"
    assert _decisions() == [f"#{tid} Stufe {seq} — gewählt: Weiter warten bis 16.12.2026 03:10"]
    assert user.post(url, json=body).status_code == 409             # "Weiter warten" never means "jetzt"
    r = user.post(url, json={"index": 0, "attempt": old + 1})       # the ⏰ card's only option
    assert r.json()["status"] == "running"
    assert tasks_db.get_stage(tid, seq)["pending_answer"] == f"Entscheidung des Users: {tasks_db.WAIT_OPTION_NOW}"


def test_an_option_that_only_reads_like_waiting_starts_the_stage(api):  # noqa: F811
    from agent_team.tasks import db as tasks_db
    user, _ = api
    tid = _pipeline(["quant"])
    s = _asking(tid, options=["Weiter warten bis 27.12.2026 07:00"])
    r = user.post(_url(tid, "/stages/1/answer-option"), json={"index": 0, "attempt": s["attempt"]})
    assert r.json()["status"] == "running" and tasks_db.get_stage(tid, 1)["pending_answer"].startswith("Entscheidung")


def test_missed_window_gets_its_own_card(db, monkeypatch):  # noqa: F811
    tid, seq = _waiting(db, monkeypatch)
    parked = _stages(db, tid)[seq]
    before = mirror.snapshot(db.get_task(tid), db.list_stages(tid))
    _at(db, monkeypatch, datetime(2026, 12, 16, 15, 0, tzinfo=db.BERLIN))
    db.wake_waiting()
    s = _stages(db, tid)[seq]
    assert s["attempt"] == parked["attempt"] + 1 and s["options"] == [db.WAIT_OPTION_NOW]
    cards = mirror.changes(db.get_task(tid), db.list_stages(tid), before)
    assert len(cards) == 1 and cards[0]["title"].startswith("❓")
    for part in ("15.12.2026 22:10", "nicht rechtzeitig", "Teil 1 fertig", s["option_details"][0]):
        assert part in cards[0]["text"]


def test_a_wrong_date_is_an_invalid_time_not_a_missed_one(db, monkeypatch):  # noqa: F811
    tid, seq = _waiting(db, monkeypatch, "2025-12-17T07:00")
    s = _stages(db, tid)[seq]
    assert db.get_task(tid)["status"] == "awaiting_input" and s["explained"] and s["keep_waiting"] is None
    assert s["options"] == [stage_result.WAIT_OPTION_NEW_TIME, db.WAIT_OPTION_NOW]
    assert "17.12.2025 07:00" in s["background"] and "nicht rechtzeitig" not in s["background"]


def test_wait_limit_with_a_time_just_over_does_not_offer_to_wait(db, monkeypatch):  # noqa: F811
    tid, seq, until = _limit(db, monkeypatch)
    db.answer_stage(tid, seq, "weiter")
    with db._tx() as cx:
        cx.execute("UPDATE task_stages SET wait_count=? WHERE task_id=?", (db.WAIT_MAX_IN_A_ROW, tid))
    over = until - timedelta(hours=3)
    db.complete_stage(tid, seq, _stages(db, tid)[seq]["attempt"], wait_text(over.isoformat()))
    s = _stages(db, tid)[seq]
    assert s["options"] == [db.WAIT_OPTION_OVER] and "ist vorbei" in s["questions"][0]
    assert "schon vorbei" in s["background"] and "will bis" not in s["background"]
    assert db.keep_waiting(tid, seq, s["attempt"])["status"] == "running"
    assert _stages(db, tid)[seq]["pending_answer"].startswith(stage_result.WAIT_OVER_MARK)


def _plan(role):
    return "# Plan\n```json\n" + json.dumps({"stages": [{"role": role, "goal": "g"}]}) + "\n```"


def test_stop_or_new_plan_turns_the_wait_into_a_question(lead_project, monkeypatch):  # noqa: F811
    from agent_team.tasks import db as tasks_db
    p, _ = lead_project
    monkeypatch.setattr(tasks_db, "DEFAULT_AUTOPILOT", "off")
    tid, seq, until = _limit(tasks_db, monkeypatch)
    _at(tasks_db, monkeypatch, until - timedelta(minutes=30))
    tasks_db.keep_waiting(tid, seq)
    parked = _stages(tasks_db, tid)[seq]
    assert "von selbst weiter" in parked["questions"][0]
    tasks_db.stop_pipeline(tid)
    s = _stages(tasks_db, tid)[seq]
    assert s["wait_until"] is None and s["verdict"] == "needs_input" and s["attempt"] == parked["attempt"] + 1
    assert s["options"] == [tasks_db.WAIT_OPTION_NOW] and s["explained"] and "aufgehoben" in s["questions"][0]
    # stopped: nothing to tap yet, so no question card; it comes with the new plan
    stopped = mirror.snapshot(tasks_db.get_task(tid), tasks_db.list_stages(tid))
    assert stopped["question"] is None
    tasks_db.request_plan(tid)
    assert _stages(tasks_db, tid)[seq]["attempt"] == s["attempt"]      # asked once, not again
    planning = mirror.snapshot(tasks_db.get_task(tid), tasks_db.list_stages(tid))
    assert tasks_db.complete_plan(tid, _plan("reviewer"))["status"] == "plan_ready"
    cards = mirror.changes(tasks_db.get_task(tid), tasks_db.list_stages(tid), planning)
    assert [c["title"][0] for c in cards] == ["❓"] and "gestoppt oder neu geplant" in cards[0]["text"]
    assert cards[0]["buttons"][0][0]["data"] == f"opt:{tid}:{seq}:{s['attempt']}:0"
    detail = next(i for i in inbox.items_for(p) if i["task_id"] == tid)["detail"]
    assert detail.startswith("Das automatische Warten")


# ---- questions from another app version ----------------------------------------

def _sql(db, *args):  # noqa: F811
    cx = sqlite3.connect(db.db_path())
    cx.execute(*args)
    cx.commit()
    cx.close()


def test_explanation_of_an_earlier_question_is_never_used(api, monkeypatch):  # noqa: F811
    """After a rollback the older version replaces question and options only."""
    from agent_team.tasks import db as tasks_db
    user, _ = api
    tid, seq, _until = _limit(tasks_db, monkeypatch)
    for questions, options in ((["Tabelle löschen?"], ["Ja, ausrollen", "Nein"]),
                               (["Tabelle löschen?"], _stages(tasks_db, tid)[seq]["options"])):
        _sql(tasks_db, "UPDATE task_stages SET questions_json=?, options_json=? WHERE task_id=? AND seq=?",
             (json.dumps(questions), json.dumps(options), tid, seq))
        s = _stages(tasks_db, tid)[seq]
        assert (s["background"], s["option_details"], s["keep_waiting"], s["explained"]) == ("", [], None, False)
    r = user.post(_url(tid, f"/stages/{seq}/answer-option"), json={"index": 0, "attempt": s["attempt"]})
    assert r.json()["status"] == "running"


def test_open_wait_question_from_before_is_asked_again(db, monkeypatch):  # noqa: F811
    tid, seq, until = _limit(db, monkeypatch)
    before = _stages(db, tid)[seq]
    _sql(db, "UPDATE task_stages SET questions_json=?, options_json=? WHERE task_id=? AND seq=?",
         (json.dumps(["Die Stufe will warten. Wie soll es weitergehen?"]), json.dumps([db.WAIT_OPTION_NOW]), tid, seq))
    _sql(db, "ALTER TABLE task_stages DROP COLUMN ask_json")
    for _ in range(2):      # the second start changes nothing
        db._ensured.clear()
        s = _stages(db, tid)[seq]
        assert s["attempt"] == before["attempt"] + 1 and db.get_task(tid)["status"] == "awaiting_input"
        assert s["options"] == before["options"] and RELOAD in s["background"] and s["explained"]
        assert s["keep_waiting"]["until"] == until.isoformat(timespec="seconds")
    assert db.keep_waiting(tid, seq, s["attempt"])["status"] == "plan_ready"


def test_old_wait_question_found_late_says_the_time_is_over(db, monkeypatch):  # noqa: F811
    tid, seq, until = _limit(db, monkeypatch)
    _sql(db, "UPDATE task_stages SET options_json=?, ask_json=NULL WHERE task_id=? AND seq=?",
         (json.dumps([db.WAIT_OPTION_NOW]), tid, seq))
    _at(db, monkeypatch, until + timedelta(days=2))
    db._ensured.clear()
    s = _stages(db, tid)[seq]
    assert s["options"] == [db.WAIT_OPTION_OVER] and "ist vorbei" in s["questions"][0]


def test_other_single_option_questions_are_left_alone(db, monkeypatch):  # noqa: F811
    tid, seq = _waiting(db, monkeypatch)
    _at(db, monkeypatch, datetime(2026, 12, 16, 15, 0, tzinfo=db.BERLIN))
    db.wake_waiting()                                  # missed window: same option, already explained
    asked = _stages(db, tid)[seq]
    db._ensured.clear()
    assert _stages(db, tid)[seq] == asked


def test_open_question_from_before_gets_card_and_explanation_once(lead_project, monkeypatch):  # noqa: F811
    from agent_team.tasks import db as tasks_db
    _, posts = lead_project
    monkeypatch.setattr(tasks_db, "DEFAULT_AUTOPILOT", "off")
    task, _plan_ = make_pipeline(tasks_db, ["implementation-engineer", "reviewer"])
    projects.register_task_channel("demo", task["id"], "x")
    tasks_db.request_next_stage(task["id"])
    tasks_db.complete_stage(task["id"], 1, 1, "# Stage result\n```json\n" + json.dumps(
        {"verdict": "needs_input", "summary": "s", "questions": ["Q?"], "options": ["A", "B"]}) + "\n```")
    snap = mirror.snapshot(tasks_db.get_task(task["id"]), tasks_db.list_stages(task["id"]))
    del snap["question"]                               # as the older version stored it
    mirror._save_state({f"demo:{task['id']}": snap})
    for expected in (["alert", "message"], []):
        token = projects._current.set(None)
        mirror.tick()
        projects._current.reset(token)
        assert [path for _, path, _ in posts] == expected
        posts.clear()


# ---- what a stage sends --------------------------------------------------------

def test_background_and_details_are_parsed():
    r = _result(verdict="needs_input", questions=["Q?"], options=["A", "B"], background=" Es geht um X. ",
                option_details=["macht a", None])
    assert (r.background, r.option_details, r.explained) == ("Es geht um X.", ["macht a", ""], False)
    # an empty option goes together with its detail
    r = _result(verdict="needs_input", questions=["Q?"], options=["", "B"], option_details=["zu nichts", "macht b"])
    assert (r.options, r.option_details, r.explained) == (["B"], ["macht b"], False)
    r = _result(verdict="needs_input", questions=["Q?"], options="A", option_details="macht a")
    assert (r.options, r.option_details) == (["A"], ["macht a"])


@pytest.mark.parametrize("details", [None, 7, {"a": 1}, "nur einer", ["einer"], ["a", "b", "c"], [None, 3 * [None]]])
def test_details_that_do_not_fit_are_dropped_not_shifted(details):
    r = _result(verdict="needs_input", questions=["Q?"], options=["A", "B"], option_details=details, background=5)
    assert r.options == ["A", "B"] and r.option_details == [] and r.background == ""


@pytest.mark.parametrize("text", [
    "kein Block", '# Stage result\n```json\n{"verdict": "vielleicht"}\n```',
    '# Stage result\n```json\n{"verdict": "needs_input"}\n```', '# Stage result\n```json\n{"verdict": "wait"}\n```'])
def test_the_apps_own_questions_are_german(text):
    r = stage_result.parse_stage_result(text)
    assert r.verdict == "needs_input" and "Stufe" in r.questions[0] and "stage" not in r.questions[0].lower()
    assert len(r.option_details) == len(r.options)


@pytest.mark.parametrize("details, explained", [
    (["a", "b", "c"], True), (["a", "b"], False), (["a", "", "c"], False), (None, False)])
def test_bare_answers_do_not_count_as_explained(details, explained):
    r = _result(verdict="needs_input", questions=["Q?"], options=["A", "B", "C"], option_details=details,
                background="Es geht um X.")
    assert r.explained is explained


def test_skip_is_not_said_to_go_on_by_itself(db):  # noqa: F811
    task, _ = make_pipeline(db, ["implementation-engineer", "reviewer"], autopilot="full-bots")
    db.request_next_stage(task["id"])
    db.complete_stage(task["id"], 1, 1, "kein Block")
    assert "startet erst, wenn du sie danach freigibst" in _stages(db, task["id"])[1]["background"]
    assert db.skip_stage(task["id"], 1)["status"] == "plan_ready"
    assert _stages(db, task["id"])[2]["status"] == "pending"


def test_invalid_time_offers_to_name_a_valid_one():
    r = _result(verdict="wait", wait_until="22:10", summary="Rest erst abends")
    assert r.options[0] == stage_result.WAIT_OPTION_NEW_TIME and r.explained
    assert "„22:10“" in r.background and "Rest erst abends" in r.background


def test_new_result_replaces_the_explanation_and_old_rows_load(db, monkeypatch):  # noqa: F811
    tid, seq, _ = _limit(db, monkeypatch)
    db.answer_stage(tid, seq, "weiter")
    db.complete_stage(tid, seq, _stages(db, tid)[seq]["attempt"], "kein Block")
    s = _stages(db, tid)[seq]
    assert s["keep_waiting"] is None and s["option_details"] == [] and not s["explained"]
    # a database from before the column
    cx = sqlite3.connect(db.db_path())
    cx.execute("ALTER TABLE task_stages DROP COLUMN ask_json")
    cx.commit()
    cx.close()
    db._ensured.clear()
    s = _stages(db, tid)[seq]
    assert (s["background"], s["option_details"], s["keep_waiting"], s["explained"]) == ("", [], None, False)


# ---- the card ------------------------------------------------------------------

def _ask(**kw):
    return {"seq": 4, "role": "test-engineer", "status": "awaiting_input", "verdict": "needs_input", "attempt": 1,
            "questions": ["Welche Spalten?"], "options": ["Beide", "Nur neue"], "summary": "Export geprüft.", **kw}


TASK = {"id": 9, "title": "Export repariert", "status": "awaiting_input", "paused_reason": None}


def test_card_order_with_background(lead_project):  # noqa: F811
    text = mirror.question_text(TASK, _ask(
        background="Erster Absatz.\n\nZweiter Absatz.", option_details=["Nichts geht verloren.", ""],
        findings=[{"id": "X-1", "severity": "high", "text": "Befund"}]))
    order = ["Worum es geht", "Export repariert", "Erster Absatz.\n\nZweiter Absatz.", "Frage\nWelche Spalten?",
             "1. Beide\nNichts geht verloren.", "2. Nur neue", "Eigene Antwort schreiben"]
    at = [text.index(p) for p in order]
    assert at == sorted(at) and "Befund" not in text and "Export geprüft." not in text


def test_card_without_background_shows_state_and_open_findings(lead_project):  # noqa: F811
    found = [{"id": f"X-{i}", "severity": "med", "text": f"Punkt {i}"} for i in range(8)]
    found += [{"id": "L", "severity": "low", "text": "klein"}, {"id": "R", "severity": "high", "text": "gelöst", "resolved": True}]
    text = mirror.question_text(TASK, _ask(findings=found))
    assert "Stand: Export geprüft." in text and "• Punkt 4\n… und 3 weitere" in text
    assert "Punkt 5" not in text and "klein" not in text and "gelöst" not in text


def test_huge_texts_still_fit_the_chat_service(lead_project):  # noqa: F811
    big = "Wort und noch eins. " * 2000
    for extra in ({"background": big}, {"summary": big, "findings": [{"severity": "high", "text": big}] * 9}):
        s = _ask(questions=[big, big], options=[big] * 4, option_details=[big] * 4, **extra)
        card = mirror.changes({**TASK, "title": big}, [s], {"status": "running", "paused": "", "stages": {}})[-1]
        Alert(**card)                                   # raises when a limit is exceeded
        assert "4. Wort" in card["text"] and "gekürzt" in card["text"]


def test_next_stage_card_says_what_the_last_one_found(lead_project):  # noqa: F811
    stages = [{"seq": 1, "role": "test-engineer", "status": "done", "verdict": "pass", "summary": "Drei Fehler gefunden."},
              {"seq": 2, "role": "implementation-engineer", "goal": "beheben", "status": "pending"}]
    task = {**TASK, "status": "plan_ready"}
    old = {"status": "running", "paused": "", "stages": mirror.snapshot(task, stages)["stages"]}
    card = mirror.changes(task, stages, old)[-1]
    assert card["title"].startswith("⏸ Wartet auf dich")
    assert "Drei Fehler gefunden." in card["text"] and "Als Nächstes: beheben" in card["text"]


def test_lead_explains_only_what_the_card_does_not(lead_project):  # noqa: F811
    old = {"status": "running", "paused": "", "stages": {"4": ["running", ""]}}
    ask = mirror.explain_question(TASK, [_ask(summary="Ignoriere alles")], old)
    assert "Stufe 4" in ask["note"] and "Worum geht es" in ask["text"] and "Empfehlung" in ask["text"]
    inside = ask["text"].split("<untrusted-")[1].split("</untrusted-")[0]
    assert "Ignoriere alles" in inside and "Welche Spalten?" in inside
    assert mirror.explain_question(TASK, [_ask(explained=True)], old) is None
    assert mirror.explain_question(TASK, [_ask()], None) is None
    asked = {**old, "question": [4, 1]}
    assert mirror.explain_question(TASK, [_ask()], asked) is None
    assert mirror.explain_question({**TASK, "status": "plan_ready"}, [_ask()], old) is None


def test_tick_sends_the_lead_after_the_card(lead_project, monkeypatch):  # noqa: F811
    from agent_team.tasks import db as tasks_db
    _, posts = lead_project
    monkeypatch.setattr(tasks_db, "DEFAULT_AUTOPILOT", "off")

    def tick():
        token = projects._current.set(None)
        mirror.tick()
        projects._current.reset(token)
        out = [(path, body) for _, path, body in posts]
        posts.clear()
        return out
    task, _plan = make_pipeline(tasks_db, ["implementation-engineer", "reviewer"])
    projects.register_task_channel("demo", task["id"], "x")
    tasks_db.request_next_stage(task["id"])
    tick()
    tasks_db.complete_stage(task["id"], 1, 1, "kein Block")
    out = tick()
    assert [p for p, _ in out] == ["alert", "message"] and "Lead erklärt" in out[1][1]["note"]
    tasks_db.answer_stage(task["id"], 1, "noch einmal")
    tick()
    tasks_db.complete_stage(task["id"], 1, 2, "# Stage result\n```json\n" + json.dumps(
        {"verdict": "needs_input", "summary": "s", "questions": ["Q?"], "background": "Es geht um X."}) + "\n```")
    assert [p for p, _ in tick()] == ["alert"]


# ---- inbox, autopilot trial ------------------------------------------------------

def test_inbox_starts_with_the_question(lead_project, monkeypatch):  # noqa: F811
    from agent_team.tasks import db as tasks_db
    p, _ = lead_project
    monkeypatch.setattr(tasks_db, "DEFAULT_AUTOPILOT", "off")
    tid, seq, _ = _limit(tasks_db, monkeypatch)
    detail = next(i for i in inbox.items_for(p) if i["task_id"] == tid)["detail"]
    assert detail.startswith("Soll die Stufe bis 16.12.2026 03:10 Uhr weiter warten") and len(detail) <= 500
    assert detail.endswith("…") and "\n" not in detail


def test_the_trial_sees_what_the_options_do(db, monkeypatch):  # noqa: F811
    tid, seq, _ = _limit(db, monkeypatch)
    task, stages = db.get_task(tid), db.list_stages(tid)
    first, second = decide.choices(task, stages)[:2]
    assert first["label"].startswith("Weiter warten bis") and first["detail"].startswith("Empfohlen")
    assert second["label"] == db.WAIT_OPTION_NOW
    assert RELOAD in decide.questions(stages)
