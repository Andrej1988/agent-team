"""The lead's small run: a task finished or stopped, its chat is quiet."""

from __future__ import annotations

import asyncio
import json

import pytest

from agent_team.worker import lead, scouts

H = 3600.0
NOW = 1_800_000_000.0
LEAD = {"id": "lead", "lead": True, "channel": "demo-lead", "every_hours": 24}
DONE = {"id": 1, "title": "Export", "state": "done", "key": "k1", "summary": "Fertig.", "quiet_s": 2 * H}
WAIT = {"id": 2, "title": "Import", "state": "waiting", "updated_at": "u1", "waits_for": "answer", "quiet_s": 2 * H}


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """tick() against a fake web app, clock and agent."""
    team = tmp_path / "team"
    (team / "scouts").mkdir(parents=True)
    ctl = tmp_path / "ctl"
    monkeypatch.setattr(lead, "_event_checked", {})
    monkeypatch.setattr(scouts, "_running", set())
    monkeypatch.setattr(lead.pipeline, "load_role", lambda r: type("R", (), {"body": "LEAD"})())

    class World:
        scout = dict(LEAD)
        now = NOW
        budget = (True, "")
        broken = False
        answer = None

        def __init__(self):
            self.rows, self.gets, self.prompts, self.posts, self.full, self.made = [DONE], 0, [], [], 0, []
            scouts.save_state(ctl, "lead", {"last_run": NOW - 5 * H})

        @property
        def state(self):
            return scouts.load_state(ctl, "lead")

        def tick(self, hours=0.0):
            self.now += hours * H

            async def go():
                bg: set = set()
                scouts.tick({"scouts": [self.scout]}, team, ctl, "x", str(tmp_path), "http://api", bg)
                await asyncio.gather(*bg)
            asyncio.run(go())
            return len(self.prompts)

    w = World()
    monkeypatch.setattr(scouts.time, "time", lambda: w.now)
    monkeypatch.setattr(scouts, "_budget_ok", lambda base: w.budget)

    def get(base, path, timeout=30):
        assert path == "/api/tasks/closeout"
        w.gets += 1
        return w.rows

    async def agent(prompt, *a, **k):
        w.prompts.append(prompt)
        if w.broken:
            raise RuntimeError("agent died")
        out = w.answer or {"closeout": [{"id": 1, "note": "Fertig.", "open": ["Preis?"]}],
                           "waiting": [{"id": 2, "note": "Antwort fehlt."}],
                           "recommend": [{"id": 9, "note": "x"}], "create": [{"from": 1, "title": "Neu", "details": "d"},
                                      {"from": 2, "title": "Nicht fertig", "details": "d"}]}
        return "# Lead\n```json\n" + json.dumps(out) + "\n```", {}

    async def full(*a, **k):
        w.full += 1
    monkeypatch.setattr(lead, "_get", get)
    monkeypatch.setattr(lead, "_post", lambda base, path, body: w.posts.append((path, body)))
    monkeypatch.setattr(lead.tasks_api, "create_task", lambda title, details, prio, repos, **k: w.made.append(details) or {
        "id": 50 + len(w.made), "title": title, "details": details})
    monkeypatch.setattr(scouts, "_run_agent", agent)
    monkeypatch.setattr(lead, "run_lead", full)
    return w


def test_finished_and_stopped_tasks_get_their_cards_and_nothing_else(world):
    world.rows = [DONE, WAIT]
    assert world.tick() == 1 and world.full == 0
    assert [(p, b["title"]) for p, b in world.posts] == [
        ("/api/notify/demo-lead", "Noch offen: #1 Export"), ("/api/notify/demo-lead", "Wartet auf dich: #2 Import")]
    st = world.state
    assert st["last_run"] == NOW - 5 * H          # the daily run keeps its time
    assert st["closeout_keys"] == {"1": "k1"} and "running_since" not in st and "last_attempt" not in st
    assert len(world.made) == 1 and "(Folge-Task von #1," in world.made[0]   # only of the finished one
    assert '"recommend"' not in world.prompts[0] and "{follow}" not in world.prompts[0]


@pytest.mark.parametrize("case", ["taken", "refused", "none", "no buttons", "malformed"])
def test_the_card_shows_the_prediction_when_there_is_one(world, monkeypatch, case):
    row = {**WAIT, "choices": [{"data": "retry:2:1", "label": "Stufe 1 erneut versuchen"}]}
    if case == "no buttons":
        row["choices"] = []
    answer = {"none": None, "malformed": "ja"}.get(case, {"data": "retry:2:1", "why": "w", "touches": []})
    world.rows = [row]
    world.answer = {"waiting": [{"id": 2, "note": "Antwort fehlt.", "answer": answer}]}

    guesses = []

    def post(base, path, body):
        if path.endswith("/would_answer"):
            if case == "refused":
                raise OSError("409")
            assert body["updated_at"] == "u1" and body["text"] == ""
            guesses.append(body["data"])
            return {"line": "Autopilot hätte geantwortet: x" if body["data"] else ""}
        world.posts.append((path, body))
    monkeypatch.setattr(lead, "_post", post)
    world.tick()
    (_, card), = world.posts
    assert card["text"] == "Antwort fehlt." + ("\n\nAutopilot hätte geantwortet: x" if case == "taken" else "")
    # "none" is said too: it takes an earlier guess back
    assert guesses == {"taken": ["retry:2:1"], "none": [""], "malformed": [""]}.get(case, [])
    assert ("retry:2:1" in world.prompts[0]) == (case != "no buttons")


@pytest.mark.parametrize("quiet", [None, 0, H - 1])
def test_waits_for_a_quiet_chat(world, quiet):
    world.rows = [{**DONE, "quiet_s": quiet}]
    assert world.tick() == 0


def test_only_the_quiet_ones_are_shown(world):
    world.rows = [DONE, {**DONE, "id": 3, "title": "Unruhig", "quiet_s": 60}]
    world.tick()
    assert "#1 Export" in world.prompts[0] and "Unruhig" not in world.prompts[0]


def test_an_older_web_app_starts_nothing(world):
    world.rows = [{k: v for k, v in DONE.items() if k != "quiet_s"}]
    assert world.tick() == 0


def test_one_state_starts_one_run(world):
    world.tick()
    assert world.tick(3) == 1
    world.rows = [{**DONE, "key": "k2"}]
    assert world.tick(3) == 2


@pytest.mark.parametrize("how", ["error", "skipped", "no block"])
def test_no_loop_when_the_run_brings_nothing(world, how):
    world.broken = how == "error"
    world.answer = {"closeout": []} if how == "skipped" else None
    if how == "no block":
        world.answer = "kaputt"
    world.tick()
    assert world.posts == [] and world.tick(3) == 1
    assert "closeout_keys" not in world.state     # still new to the daily run


def test_two_hours_between_runs_and_then_bundled(world):
    world.tick()
    world.rows = [{**DONE, "id": 3, "key": "a"}]
    assert world.tick(1) == 1
    world.rows = [{**DONE, "id": i, "key": "a"} for i in (3, 4)]
    assert world.tick(1.1) == 2
    assert "#3" in world.prompts[1] and "#4" in world.prompts[1]


def test_not_right_after_the_daily_run(world, tmp_path):
    scouts.save_state(tmp_path / "ctl", "lead", {"last_run": NOW - H})
    assert world.tick() == 0 and world.gets == 0
    assert world.tick(1.1) == 1


def test_the_web_app_is_asked_every_ten_minutes_at_most(world):
    world.rows = []
    world.tick()
    world.tick(0.1)
    assert world.gets == 1
    world.tick(0.1)
    assert world.gets == 2


def test_the_daily_run_goes_first(world):
    assert world.tick(20) == 0 and world.full == 1


def test_budget_holds_it_and_the_task_is_not_used_up(world):
    world.budget = (False, "Wochenlimit")
    assert world.tick() == 0 and "event_keys" not in world.state
    world.budget = (True, "")
    assert world.tick(0.2) == 1


@pytest.mark.parametrize("change", [{"events": False}, {"channel": None}, {"lead": False}])
def test_switched_off(world, change):
    world.scout = {**LEAD, **change}
    assert world.tick() == 0 and world.gets == 0


def test_clean_task_is_nominated(world, monkeypatch):
    asked = []
    monkeypatch.setattr(lead, "autoclose", lambda base, tid, body: asked.append(tid) or ("closed", []))
    world.answer = {"closeout": [{"id": 1, "note": "n", "did": "d", "why": "w", "open": [], "decision": [],
                                  "check_later": [], "leftover": [], "discuss": False}]}
    world.tick()
    assert asked == [1] and world.posts == [] and world.state["closeout_keys"] == {"1": "k1"}


def test_the_daily_prompt_kept_its_rules():
    p = lead.build_prompt(LEAD, "x", [], [], "", {}, "", "")
    for part in ('"create" a follow-up idea', '"check_later": only what', "Stopped tasks waiting", "Only report what is still"):
        assert p.count(part) == 1
    assert "{follow}" not in p and "SITTING_RULES" not in p and '{"recommend"' in p


AUTO = {"touches": [], "same_topic": [], "question": False, "later": False}
FOLLOW = {"from": 1, "title": "Neu", "details": "d", "covers": ["Rest"], "note": "Klar nötig.", "complexity": "low",
          "complexity_reason": "Klein.", "auto": AUTO}
CLOSE = {"id": 1, "note": "n", "did": "d", "why": "w", "open": [], "decision": [], "check_later": ["Lauf ansehen"],
         "leftover": ["Rest"], "discuss": False}


@pytest.mark.parametrize("case,over,entry", [
    ("started", {}, {}), ("refused", {}, {}),
    ("not nominated", {"auto": None}, {}), ("no note", {"note": ""}, {}), ("malformed", {"auto": "ja"}, {}),
    ("later check", {"covers": ["Rest", "Lauf  ansehen"]}, {}), ("no points", {"covers": []}, {}),
    ("other words", {"covers": ["Der Rest"]}, {}), ("later missing", {"auto": {**AUTO, "later": None}}, {}),
    ("decision open", {}, {"decision": ["Farbe?"]}), ("to discuss", {}, {"discuss": True}), ("unmerged", {}, {}),
    ("lists missing", {}, {"check_later": None}),
    ("not of a finished task", {"from": 2}, {})])
def test_a_clearly_needed_follow_up_is_nominated_last(world, monkeypatch, case, over, entry):
    world.rows = [{**DONE, "unmerged": case == "unmerged"}, WAIT]
    world.answer = {"closeout": [{**CLOSE, **entry}], "waiting": [], "create": [{**FOLLOW, **over}]}

    def post(base, path, body):
        world.posts.append((path, body))
        if path.endswith("/autostart"):
            if case == "refused":
                raise OSError("409")
            return {"result": "started"}
    monkeypatch.setattr(lead, "_post", post)
    world.tick()
    paths = [p for p, _ in world.posts]
    if case in ("started", "refused"):
        # after the finished task's card, and a refusal brings no card of its own
        assert paths == ["/api/notify/demo-lead", "/api/tasks/51/autostart"]
        assert world.posts[-1][1] == {"note": "Klar nötig.", "complexity": "low", "complexity_reason": "Klein.",
                                      "updated_at": "", **AUTO}
    else:
        assert not [p for p in paths if p.endswith("/autostart")]


def test_both_prompts_explain_the_start(world):
    world.tick()
    for p in (world.prompts[0], lead.build_prompt(LEAD, "x", [], [], "", {}, "", "")):
        assert p.count('"later": true when') == 1 and "{AUTO}" not in p and '"later": false}' in p


def test_one_start_per_finished_task():
    rows = [{**FOLLOW, "task": {"id": i}} for i in (51, 52)]
    assert [t["id"] for t, _ in lead.startable(rows, [({"id": 1}, {"raw": CLOSE})])] == [51]


CARD = {"id": 7, "title": "Kaffee fehlt", "status": "new", "prio": 1, "details": "Alt.", "updated_at": "u1",
        "proposed_at": "p", "repos": ["app"], "lead_note": "Warum jetzt"}
GO = {"note": "Klar.", "complexity": "low", "complexity_reason": "Klein.", "auto": AUTO}


@pytest.fixture()
def cards(world, monkeypatch):
    """No finished task; open start cards and a web app that answers."""
    import io
    import urllib.error
    world.rows, world.open, world.reply = [], {"on": True, "limits": [], "cards": [CARD], "kept": []}, {}
    base_get = lead._get
    monkeypatch.setattr(lead, "_get", lambda b, path, timeout=30:
                        world.open if path == "/api/tasks/startable" else base_get(b, path, timeout))
    monkeypatch.setattr(lead.tasks_api, "list_tasks", lambda *a: [])

    def post(base, path, body, method="POST"):
        world.posts.append((path, body))
        if path.endswith("/autostart"):
            refused = world.reply.get(int(path.split("/")[3]))
            if refused:
                raise urllib.error.HTTPError(path, 409, "", {}, io.BytesIO(json.dumps({"detail": refused}).encode()))
            return {"result": "started"}
        return {"updated_at": "u2"} if method == "PATCH" else None
    monkeypatch.setattr(lead, "_post", post)
    world.answer = {"recommend": [{"id": 7, **GO}]}
    return world


def test_an_open_card_is_started_and_reported(cards):
    cards.open["kept"] = [{"id": 8, "title": "Alte Zeilen", "updated_at": "u", "reasons": ["betrifft: Löschen"]}]
    assert cards.tick() == 1 and "Kaffee fehlt" in cards.prompts[0]
    (start, body), (notify, note) = cards.posts
    assert start == "/api/tasks/7/autostart" and body["updated_at"] == "u1" and notify == "/api/notify/demo-lead"
    assert "Gestartet: #7" in note["text"] and "#8 Alte Zeilen — betrifft: Löschen" in note["text"]
    assert cards.state["last_run"] == NOW - 5 * H and cards.full == 0


def test_a_task_partly_done_is_brought_up_to_date_first(cards):
    cards.answer = {"recommend": [{"id": 7, **GO, "update": "Der Merge ist erledigt."}]}
    cards.tick()
    (patch, body), (_, start), _ = cards.posts
    assert patch == "/api/tasks/7" and body["details"].startswith("Alt.\n\nStand ") and "Merge ist erledigt" in body["details"]
    assert start["updated_at"] == "u2"


@pytest.mark.parametrize("entry,refused,why", [
    ({"auto": None, "note": "Ist schon behoben."}, None, "Ist schon behoben."),
    ({}, {"refused": ["Aufwand hoch"], "limit": False}, "Aufwand hoch")])
def test_a_card_left_is_looked_at_once_a_day(cards, entry, refused, why):
    cards.answer = {"recommend": [{"id": 7, **GO, **entry}]}
    cards.reply = {7: refused}
    assert cards.tick() == 1 and why in cards.posts[-1][1]["text"]
    assert cards.tick(2) == 1
    cards.open["cards"] = [{**CARD, "updated_at": "u9"}]        # changed: look again
    assert cards.tick(1) == 2


def test_no_room_comes_again_when_there_is(cards):
    cards.open["cards"] = [CARD, {**CARD, "id": 9}]
    cards.answer = {"recommend": [{"id": 7, **GO}, {"id": 9, **GO}]}
    cards.reply = {7: {"refused": ["es laufen schon 2"], "limit": True}}
    cards.tick()
    assert [p for p, _ in cards.posts] == ["/api/tasks/7/autostart", "/api/notify/demo-lead"]
    assert "sobald Platz ist: #7, #9 (es laufen schon 2)" in cards.posts[-1][1]["text"]
    cards.open["limits"] = ["es laufen schon 2"]
    assert cards.tick(1) == 1                                    # no agent run while nothing could start
    cards.open["limits"], cards.reply = [], {}
    assert cards.tick(1) == 2 and "Gestartet: #7, #9" in cards.posts[-1][1]["text"]


@pytest.mark.parametrize("change", [{"on": False}, {"limits": ["voll"]}, {"cards": []}])
def test_no_card_run_without_a_reason(cards, change):
    cards.open.update(change)
    assert cards.tick() == 0


def test_a_dead_card_run_is_not_repeated_at_once(cards):
    cards.broken = True
    assert cards.tick() == 1 and cards.tick(0.5) == 1 and cards.tick(1) == 2


def test_finished_tasks_come_before_the_cards(cards):
    cards.rows, cards.answer = [DONE], None
    cards.tick()
    assert "Open cards" not in cards.prompts[0]


def test_cards_do_not_wait_while_the_user_chats(cards):
    cards.budget = (False, "du arbeitest gerade selbst")        # the web app answered with "limits": []
    assert cards.tick() == 1


def test_the_lead_is_told_that_only_it_checks_deleting(cards):
    cards.tick()
    assert lead.TOUCHES_NOTE in cards.prompts[0] and lead.TOUCHES_NOTE in lead.AUTO


IDEA = {"id": 11, "title": "Tee falsch", "status": "new", "prio": 1, "details": "x", "updated_at": "u1", "repos": ["app"]}


def test_urgent_ideas_are_looked_at_and_bundled(cards):
    cards.open.update(cards=[], ideas=[IDEA], kept=[{"id": 8, "title": "Alt", "updated_at": "u", "reasons": ["betrifft: Löschen"]}])
    cards.answer = {"recommend": [{"id": 11, **GO, "auto": None, "note": "Geschmackssache."}]}
    assert cards.tick() == 1 and "have not judged it yet" in cards.prompts[0]
    text = cards.posts[-1][1]["text"]
    assert "Neue dringende Ideen" in text and "Geschmackssache" in text and "#8" not in text
    cards.open["ideas"] = [IDEA, {**IDEA, "id": 12}]
    assert cards.tick(1) == 1                                    # waits for the bundle
    cards.answer = {"recommend": [{"id": 12, **GO}]}
    assert cards.tick(1.1) == 2 and "Gestartet: #12" in cards.posts[-1][1]["text"]


def test_the_waiting_card_says_why_it_was_not_released(cards):
    cards.rows, cards.answer = [{**WAIT, "not_released": "offene schwere Befunde"}], {"waiting": [{"id": 2, "note": "Fertig."}]}
    cards.tick()
    assert "nicht selbst aus, weil: offene schwere Befunde." in cards.posts[-1][1]["text"]
