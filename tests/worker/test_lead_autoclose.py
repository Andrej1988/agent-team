"""The lead run nominates finished tasks; what the web app does not close
becomes the user's card, and nothing is ticked off before it is out."""

from __future__ import annotations

import asyncio
import json

import pytest

from agent_team.worker import lead, scouts

CLEAN = {"id": 1, "note": "Fertig.", "did": "Umlaute repariert.", "why": "Live geprüft.", "open": [],
         "decision": [], "check_later": [], "leftover": [], "discuss": False}


@pytest.mark.parametrize("change", [
    {"open": None}, {"open": "nichts"}, {"open": ["x"]}, {"discuss": None}, {"discuss": True}, {"decision": None},
    {"check_later": ["Dienstag"]}, {"leftover": "Rest"}, {"did": ""}, {"why": None}])
def test_only_a_complete_empty_entry_is_nominated(change):
    assert lead.nomination(CLEAN) == {"did": CLEAN["did"], "why": CLEAN["why"], "covered": [],
                                      "open": {"decision": [], "check_later": [], "leftover": []}}
    entry = {**CLEAN, **change}
    assert lead.nomination(entry) is None
    assert lead.nomination({k: v for k, v in entry.items() if v is not None}) is None


def test_points_with_a_task_are_nominated():
    entry = {**CLEAN, "open": ["Doku  fehlt"], "check_later": ["Dienstag"], "leftover": ["Rest"],
             "covered": [{"point": "Dienstag", "task": 7}, {"point": "x"}, "kaputt", {"point": "Rest", "task": True}]}
    made = [{"point": "Doku fehlt", "task": 8}, {"point": "Rest", "task": 8}]
    out = lead.nomination(entry, made)
    assert out["open"] == {"decision": [], "check_later": ["Dienstag"], "leftover": ["Rest", "Doku  fehlt"]}
    assert out["covered"] == [{"point": "Dienstag", "task": 7}, *made]
    assert lead.nomination(entry, made[:1]) is None and lead.nomination(entry) is None
    assert lead.nomination({**entry, "decision": ["Preis?"]}, [*made, {"point": "Preis?", "task": 8}]) is None


def test_follow_up_is_created_first_and_a_failed_one_keeps_the_card(run, monkeypatch):
    run.entries = [{**CLEAN, "check_later": ["Dienstag"]}]
    run.create = [{"from": 1, "title": "Lauf ansehen", "details": "d", "covers": ["Dienstag"]}]
    monkeypatch.setattr(lead.tasks_api, "create_task", lambda title, details, *a, **k: {
        "id": 50, "title": title, "details": details})
    run()
    assert run.asked[0][1]["covered"] == [{"point": "Dienstag", "task": 50}] and not run.cards

    def fail(*a, **k):
        raise lead.tasks_api.TasksApiError("409", 409, {"similar": [{"id": 33}]})
    monkeypatch.setattr(lead.tasks_api, "create_task", fail)
    run.rows = [{**run.rows[0], "key": "k2"}]
    run()
    assert len(run.asked) == 1 and "Lauf ansehen (sehr ähnlich: #33)" in run.cards[0]["text"]


def test_lists_reach_the_card_uncut_in_meaning():
    out = lead.parse_lead("# Lead\n```json\n" + json.dumps({"closeout": [
        {"id": 1, "note": "n", "open": "ein Punkt", "check_later": ["Dienstag"]},
        {"id": 2, "note": "n", "open": [str(i) for i in range(9)]}]}) + "\n```")
    assert out["closeout"][0]["open"] == ["ein Punkt", "Dienstag"]
    assert out["closeout"][1]["open"][-1] == "… und 3 weitere, siehe Task"


@pytest.fixture()
def run(tmp_path, monkeypatch):
    team = tmp_path / "team"
    (team / "scouts").mkdir(parents=True)
    monkeypatch.setattr(lead.pipeline, "load_role", lambda r: type("R", (), {"body": "LEAD"})())
    monkeypatch.setattr(lead.tasks_api, "list_tasks", lambda *a: [])
    monkeypatch.setattr(lead, "_budget", lambda base: {})

    class Run:
        rows = [{"id": 1, "title": "Export", "state": "done", "key": "k1", "summary": "x" * 1300 + " Offen: Rest"}]
        entries = [CLEAN]
        create: list = []
        answer = ("closed", [])
        broken = False
        asked, cards, notes, prompts = [], [], [], []

        def __call__(self):
            asyncio.run(lead.run_lead({"id": "lead", "channel": "demo-lead"}, team, tmp_path / "ctl", "x",
                                      str(tmp_path), "http://api"))
            return scouts.load_state(tmp_path / "ctl", "lead")

    r = Run()
    r.asked, r.cards, r.notes, r.prompts = [], [], [], []
    monkeypatch.setattr(lead, "_get", lambda base, path: r.rows if path.endswith("closeout") else [])
    monkeypatch.setattr(lead, "autoclose", lambda base, tid, body: r.asked.append((tid, body)) or r.answer)
    monkeypatch.setattr(scouts, "_notify", lambda base, ch, title, text, src: r.notes.append(text))

    def post(base, path, body):
        if r.broken:
            raise OSError("chat service down")
        r.cards.append(body)
    monkeypatch.setattr(lead, "_post", post)

    async def agent(prompt, *a, **k):
        r.prompts.append(prompt)
        return "# Lead\n```json\n" + json.dumps({"closeout": r.entries, "create": r.create, "summary": "ok"}) + "\n```", {}
    monkeypatch.setattr(scouts, "_run_agent", agent)
    return r


def test_closed_task_gets_no_second_card(run):
    state = run()
    assert run.asked[0][0] == 1 and run.cards == []
    assert "Selbst abgeschlossen: #1" in run.notes[0] and state["closeout_keys"] == {"1": "k1"}
    assert "Offen: Rest" in run.prompts[0]   # the last section is not cut off


@pytest.mark.parametrize("answer, line", [
    (("would_close", []), "Autopilot hätte abgeschlossen, weil: Live geprüft."),
    (("refused", ["betrifft ein Live-Repo"]), "Autopilot lässt die Karte dir, weil: betrifft ein Live-Repo"),
    (("error", ["HTTP 500"]), "Autopilot konnte nicht prüfen: HTTP 500")])
def test_everything_else_is_the_usual_card(run, answer, line):
    run.answer = answer
    run()
    card, = run.cards
    assert card["title"] == "Abschließen: #1 Export" and line in card["text"]
    assert card["buttons"][0][0]["data"] == "finish:1"


def test_an_open_point_is_never_nominated(run):
    run.entries = [{**CLEAN, "check_later": ["ersten Lauf ansehen"]}]
    run()
    assert run.asked == [] and run.cards[0]["title"].startswith("Noch offen: #1")


def test_seen_only_after_the_card_and_again_after_a_change(run):
    run.answer = ("refused", ["x"])
    run.broken = True
    assert "closeout_keys" not in run()
    run.broken = False
    assert run()["closeout_keys"] == {"1": "k1"}
    run()
    assert len(run.cards) == 1        # unchanged: not shown again
    run.rows = [{**run.rows[0], "key": "k2"}]
    assert run()["closeout_keys"] == {"1": "k2"} and len(run.cards) == 2


def test_cards_from_before_the_keys_are_not_repeated(run, tmp_path):
    (tmp_path / "ctl" / "scouts").mkdir(parents=True)
    (tmp_path / "ctl" / "scouts" / "lead.json").write_text('{"closeout_seen": [1]}')
    assert run()["closeout_keys"] == {"1": "k1"} and not run.asked and not run.cards
    run.rows = [{**run.rows[0], "key": "k2"}]
    run()
    assert run.asked[0][0] == 1


def test_older_web_app_without_keys(run, tmp_path):
    (tmp_path / "ctl" / "scouts").mkdir(parents=True)
    (tmp_path / "ctl" / "scouts" / "lead.json").write_text('{"closeout_seen": [1]}')
    keyed = [{**run.rows[0], "id": i} for i in (1, 2)]
    run.rows = [{k: v for k, v in r.items() if k != "key"} for r in keyed]
    run.entries, run.answer = [{**CLEAN, "id": 2}], ("error", ["404"])
    assert run()["closeout_seen"] == [1, 2] and len(run.cards) == 1
    run.rows = keyed
    assert run()["closeout_keys"] == {"1": "k1", "2": "k1"} and len(run.cards) == 1


def test_two_entries_for_one_task_are_one_card(run):
    run.entries = [CLEAN, {**CLEAN, "open": ["Preis?"]}]
    run()
    assert not run.asked and len(run.cards) == 1 and "Preis?" in run.cards[0]["text"]


def test_run_stops_at_five(run):
    run.rows = [{"id": i, "title": "T", "state": "done", "key": "k"} for i in range(1, 8)]
    run.entries = [{**CLEAN, "id": i} for i in range(1, 8)]
    run()
    assert len(run.asked) == 5 and len(run.cards) == 2


def test_answers_of_the_web_app(monkeypatch):
    import io
    import urllib.error

    def refuse(code, body):
        def f(*a):
            raise urllib.error.HTTPError("u", code, "m", {}, io.BytesIO(body))
        return f
    monkeypatch.setattr(lead, "_post", lambda *a: {"result": "closed"})
    assert lead.autoclose("b", 1, {}) == ("closed", [])
    monkeypatch.setattr(lead, "_post", refuse(409, b'{"detail": {"refused": ["a", "b"]}}'))
    assert lead.autoclose("b", 1, {}) == ("refused", ["a", "b"])
    for code, body in ((502, b'{"detail": "x"}'), (500, b"oops"), (422, b'{"detail": [1]}')):
        monkeypatch.setattr(lead, "_post", refuse(code, body))
        assert lead.autoclose("b", 1, {})[0] == "error"


def test_a_point_settled_since_is_nominated_with_its_proof():
    entry = {**CLEAN, "leftover": ["Dienste neu bauen"], "settled": [{"point": "Dienste  neu bauen", "proof": "Laufen neu."}]}
    assert lead.nomination(entry)["settled"] == [{"point": "Dienste neu bauen", "proof": "Laufen neu."}]
    assert lead.nomination({**entry, "settled": [{"point": "Dienste neu bauen"}]}) is None
    assert lead.nomination({**entry, "decision": ["Dienste neu bauen"]}) is None
