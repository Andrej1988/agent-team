"""Chat autopilot: rounds start while the budget allows, stop on markers,
errors or the stop button; the holdout date is fixed once set, or moves by
itself in a chat whose candidates go to a test bench."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from datetime import date
from types import SimpleNamespace

import pytest

runtime = pytest.importorskip("agent_team.chat.runtime")  # needs claude_agent_sdk (chat image)

from agent_team import projects  # noqa: E402
from agent_team.chat import log as chatlog  # noqa: E402

ALLOW = lambda: SimpleNamespace(allowed=True, reason="im Plan")  # noqa: E731
BLOCK = lambda: SimpleNamespace(allowed=False, reason="5-h-Fenster über 80 %")  # noqa: E731


@pytest.fixture()
def rt(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-research", project="demo", label="Research", cwd="/tmp")
    r = runtime.ChannelRuntime(ch, None)
    r.answers: list[str] = []

    async def fake_turn(prompt):
        # what _claude_turn would log, then the real bookkeeping of _turn
        r.prompts.append(prompt)
        r.log.append("assistant", text=r.answers.pop(0) if r.answers else "Runde erledigt.")

    r.prompts: list[str] = []
    monkeypatch.setattr(r, "_claude_turn", fake_turn)
    return r


def run_round(rt, decide=ALLOW, now=None):
    async def go():
        res = await rt.autopilot_tick(decide, now=now or 1e10)
        if rt.turn_task:
            await rt.turn_task
        return res
    return asyncio.run(go())


def test_on_creates_journal_and_fixes_holdout(rt):
    info = rt.set_autopilot(True)
    assert info["on"] and info["holdout_from"]
    d = rt.autopilot_dir()
    assert info["holdout_from"] in (d / "JOURNAL.md").read_text()
    assert (d / "trials.jsonl").exists()
    held = info["holdout_from"]
    rt.state.autopilot["holdout_from"] = held
    rt.set_autopilot(False)
    assert rt.set_autopilot(True)["holdout_from"] == held  # never moves
    saved = json.loads(rt.state_path.read_text())["autopilot"]
    assert saved["on"] and saved["holdout_from"] == held


def test_round_runs_with_rules_and_counts(rt):
    rt.set_autopilot(True)
    assert run_round(rt) == "round"
    assert run_round(rt) == "round"
    assert rt.state.autopilot["rounds"] == 2
    p = rt.prompts[0]
    assert "round 1" in p and rt.state.autopilot["holdout_from"] in p and "trials.jsonl" in p
    notes = [e["text"] for e in chatlog.read_events(rt.ch.id) if e["type"] == "system"]
    assert "🔁 Autopilot · Runde 2" in notes
    # automatic prompts are not shown as user bubbles
    assert not [e for e in chatlog.read_events(rt.ch.id) if e["type"] == "user"]


def test_off_or_busy_or_recent_user_message_waits(rt):
    assert run_round(rt) is None  # off
    rt.set_autopilot(True)
    rt.last_user_msg = 1e10 - 10
    assert run_round(rt) is None
    rt.last_user_msg = 0
    rt.last_turn_end = 1e10 - 5
    assert run_round(rt) is None
    assert rt.prompts == []


def test_budget_block_pauses_once_then_resumes(rt):
    rt.set_autopilot(True)
    assert run_round(rt, BLOCK) == "wait"
    assert run_round(rt, BLOCK) == "wait"
    waits = [e for e in chatlog.read_events(rt.ch.id) if "wartet" in str(e.get("text"))]
    assert len(waits) == 1 and rt.autopilot_info()["wait"]
    assert run_round(rt, ALLOW) == "round"
    assert rt.autopilot_info()["wait"] is None and rt.state.autopilot["on"]


@pytest.mark.parametrize("marker,title", [
    ("AUTOPILOT_FOUND: Funding-Spread übersteht den Holdout", "Autopilot: Kandidat gefunden"),
    ("**AUTOPILOT_STOP:** brauche Zugriff auf Bybit-Historie", "Autopilot wartet auf dich"),
])
def test_marker_stops_and_alerts(rt, marker, title):
    rt.set_autopilot(True)
    rt.answers = [f"Ergebnis …\n{marker}"]
    run_round(rt)
    assert not rt.state.autopilot["on"]
    alerts = [e for e in chatlog.read_events(rt.ch.id) if e["type"] == "alert"]
    assert alerts and alerts[-1]["title"] == title and "level" not in alerts[-1]  # important → push


def test_repeated_errors_switch_off(rt, monkeypatch):
    rt.set_autopilot(True)

    async def boom(prompt):
        raise RuntimeError("kaputt")
    monkeypatch.setattr(rt, "_claude_turn", boom)
    for _ in range(runtime.AUTOPILOT_MAX_ERRORS):
        assert rt.state.autopilot["on"]
        run_round(rt)
    assert not rt.state.autopilot["on"]
    assert any(e["type"] == "alert" for e in chatlog.read_events(rt.ch.id))


def test_stop_button_switches_off(rt):
    rt.set_autopilot(True)
    asyncio.run(rt.stop())
    assert not rt.state.autopilot["on"]


def test_not_in_lead_or_task_chats(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    for kw in ({"lead": True}, {"task_id": 5}, {"service": True}, {"check_of": "x:1"}):
        ch = projects.Channel(id="demo-x", project="demo", label="X", cwd="/tmp", **kw)
        r = runtime.ChannelRuntime(ch, None)
        assert not r.autopilot_info()["allowed"]
        with pytest.raises(ValueError):
            r.set_autopilot(True)


def test_holdout_can_be_chosen_beforehand(rt):
    d = rt.autopilot_dir()
    d.mkdir(parents=True)
    (d / "HOLDOUT").write_text("Holdout ab 2026-10-11 (vorher alles benutzt)\n")
    assert rt.set_autopilot(True)["holdout_from"] == "2026-10-11"
    (d / "HOLDOUT").write_text("2020-01-01")
    rt.set_autopilot(False)
    assert rt.set_autopilot(True)["holdout_from"] == "2026-10-11"  # locked once set


def test_brief_and_scouting_rounds(rt):
    rt.set_autopilot(True)
    assert "BRIEF.md" not in rt.autopilot_prompt(1)
    (rt.autopilot_dir() / "BRIEF.md").write_text("Wenig handeln.")
    p1 = rt.autopilot_prompt(1)
    assert "BRIEF.md" in p1 and "scouting round" not in p1
    p5 = rt.autopilot_prompt(runtime.AUTOPILOT_SCOUT_EVERY)
    assert "scouting round" in p5 and "GitHub" in p5


def test_sleep_marker_delays_next_round(rt):
    rt.set_autopilot(True)
    rt.answers = ["Lauf gestartet, braucht 2 h.\nAUTOPILOT_SLEEP: 90"]
    import time as _t
    before = _t.time()
    run_round(rt)
    until = rt.state.autopilot["sleep_until"]
    assert before + 89 * 60 < until < _t.time() + 91 * 60
    assert run_round(rt, now=until - 1) is None
    assert run_round(rt, now=until + 1) == "round"
    assert rt.state.autopilot["sleep_until"] is None
    rt.answers = ["AUTOPILOT_SLEEP: 9999"]
    run_round(rt)
    assert rt.state.autopilot["sleep_until"] < _t.time() + runtime.AUTOPILOT_MAX_SLEEP_MIN * 60 + 5


# ---- chats with a test bench (projects.yaml, evidence_chats) -------------------

def day(monkeypatch, iso):
    monkeypatch.setattr(runtime, "_today", lambda: date.fromisoformat(iso))


def bench_months(monkeypatch, *chats):
    monkeypatch.setitem(projects._registry, "demo",
                        dataclasses.replace(projects.get("demo"), evidence_chats=chats))


@pytest.fixture()
def bench(rt, monkeypatch):
    bench_months(monkeypatch, ("demo-research", 12))
    day(monkeypatch, "2027-01-01")
    return rt


@pytest.mark.parametrize("today,months,first", [
    ("2027-01-01", 12, "2026-01-01"), ("2027-01-31", 12, "2026-01-01"), ("2027-02-01", 12, "2026-02-01"),
    ("2027-12-31", 12, "2026-12-01"), ("2027-01-15", 1, "2026-12-01"), ("2027-06-15", 5, "2027-01-01"),
    ("2027-06-15", 6, "2026-12-01"), ("2027-03-31", 60, "2022-03-01")])
def test_locked_months_move_at_the_start_of_a_month(bench, monkeypatch, today, months, first):
    bench.set_autopilot(True)              # switched on earlier: the date of that day must not stick
    bench_months(monkeypatch, ("demo-research", months))
    day(monkeypatch, today)
    assert bench.autopilot_info()["holdout_from"] == first
    prompt = bench.autopilot_prompt(1)
    assert f"from {first} onward" in prompt and f"on or after {first}" in prompt


def test_the_month_changes_in_utc(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    try:
        monkeypatch.setattr(time, "time", lambda: 1801438200.0)       # 2027-01-31 23:30 UTC, already February in Berlin
        assert runtime._today() == date(2027, 1, 31)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_bench_chat_does_not_use_the_fixed_date(bench):
    d = bench.autopilot_dir()
    d.mkdir(parents=True)
    (d / "HOLDOUT").write_text("2020-01-01")
    bench.state.autopilot["holdout_from"] = "2025-03-01"              # from the time before the test bench
    assert bench.set_autopilot(True)["holdout_from"] == "2026-01-01"
    prompt = bench.autopilot_prompt(1)
    assert "2026-01-01" in prompt and "2025-03-01" not in prompt and "2020-01-01" not in prompt
    assert bench.state.autopilot["holdout_from"] == "2025-03-01"      # kept for the day the setting goes


def test_when_the_setting_goes_the_chat_keeps_a_locked_period(bench, monkeypatch):
    (bench.autopilot_dir()).mkdir(parents=True)
    (bench.autopilot_dir() / "HOLDOUT").write_text("2026-12-31")      # not read while the test bench is there
    bench.set_autopilot(True)
    bench_months(monkeypatch)
    day(monkeypatch, "2027-06-01")
    assert bench.autopilot_info()["holdout_from"] == "2026-01-01"     # the date of its first start, as in other chats
    assert "from 2026-01-01 onward" in bench.autopilot_prompt(1)


def test_a_bench_chat_hands_over_and_goes_on(bench):
    bench.set_autopilot(True)
    for n in (1, runtime.AUTOPILOT_SCOUT_EVERY):
        prompt = bench.autopilot_prompt(n)
        assert "AUTOPILOT_FOUND" not in prompt and "AUTOPILOT_STOP: <reason>" in prompt
        assert "One-shot" not in prompt and "handed to the test bench" in prompt
        assert "names an earlier date, the earlier date applies" in prompt
    bench.answers = ["Kandidat übergeben.\nAUTOPILOT_FOUND: Idee A", "Nächste Idee.",
                     "AUTOPILOT_FOUND: Idee B\nAUTOPILOT_STOP: kein Zugriff auf die Kurse"]
    assert run_round(bench) == "round" and bench.state.autopilot["on"]
    assert run_round(bench) == "round" and bench.state.autopilot["on"]
    assert not [e for e in chatlog.read_events(bench.ch.id) if e["type"] == "alert"]
    assert run_round(bench) == "round" and not bench.state.autopilot["on"]
    alerts = [e for e in chatlog.read_events(bench.ch.id) if e["type"] == "alert"]
    assert [(a["title"], a["text"]) for a in alerts] == [("Autopilot wartet auf dich", "kein Zugriff auf die Kurse")]


def test_journal_and_note_of_a_bench_chat(bench):
    bench.set_autopilot(True)
    head = (bench.autopilot_dir() / "JOURNAL.md").read_text()
    assert "jüngsten 12 Monate" in head and "2026-01-01" not in head and "fest" not in head
    note = [e["text"] for e in chatlog.read_events(bench.ch.id) if e["type"] == "system"][-1]
    assert "derzeit ab 2026-01-01" in note and "rückt jeden Monat" in note


def test_other_chats_of_the_project_keep_the_fixed_date(rt, monkeypatch):
    bench_months(monkeypatch, ("demo-other", 12))
    day(monkeypatch, "2027-01-01")
    rt.autopilot_dir().mkdir(parents=True)
    (rt.autopilot_dir() / "HOLDOUT").write_text("2024-05-06")
    assert rt.set_autopilot(True)["holdout_from"] == "2024-05-06"
    prompt = rt.autopilot_prompt(1)
    assert "from 2024-05-06 onward" in prompt and "One-shot holdout" in prompt
    assert "AUTOPILOT_FOUND" in prompt and "test bench" not in prompt
    assert "fest seit" in (rt.autopilot_dir() / "JOURNAL.md").read_text()


def test_the_setting_in_projects_yaml(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "_registry", {})
    cfg = tmp_path / "projects.yaml"

    def load(value):
        cfg.write_text(f"projects:\n  shop:\n    tasks: false\n    evidence_chats: {value}\n")
        return projects.load(cfg)["shop"]
    p = load("{c-shop-lab: 12, shop-b: 60}")
    assert [p.evidence_months(c) for c in ("c-shop-lab", "shop-b", "shop-c")] == [12, 60, 0]
    assert load("").evidence_months("c-shop-lab") == 0
    for bad in ("12", "false", "[]", "[c-shop-lab]", "{C-Shop: 12}", "{7: 12}", "{c-shop-lab: 0}", "{c-shop-lab: 61}",
                "{c-shop-lab: true}", "{c-shop-lab: '12'}", "{c-shop-lab: 12.0}", "{c-shop-lab: }"):
        with pytest.raises(ValueError, match="evidence_chats"):
            load(bad)


NOTICE = ("You've hit your monthly spend limit · raise it at https://example.invalid/usage"
          "?from=cc_cli_limit_message · your 5-hour limit resets 11:30pm (Europe/Berlin)")


def test_limit_notice_sleeps_until_reset_and_does_not_count(rt):
    rt.set_autopilot(True)
    rt.answers = [NOTICE]
    now = time.time()
    run_round(rt, now=now)
    ap = rt.state.autopilot
    assert ap["on"] and ap["rounds"] == 0 and ap["limit_hits"] == 1
    assert ap["sleep_until"] > now + 60 and "Nutzungslimit" in ap["wait"]
    # no new round before the reset
    rt.last_turn_end = 0
    assert run_round(rt, now=now + 60) is None


def test_repeated_limit_rounds_are_hidden(rt):
    rt.set_autopilot(True)
    rt.answers = [NOTICE, NOTICE, NOTICE]
    for _ in range(3):
        rt.state.autopilot["sleep_until"] = None
        rt.last_turn_end = 0
        run_round(rt)
    visible = [e for e in chatlog.read_events(rt.ch.id) if e["type"] in ("assistant", "system")]
    assert sum(1 for e in visible if e["type"] == "assistant") == 1
    assert sum(1 for e in visible if "Autopilot · Runde" in str(e.get("text"))) == 1
    assert sum(1 for e in visible if "wartet" in str(e.get("text"))) == 1
    assert rt.state.autopilot["rounds"] == 0


def test_limit_hits_reset_after_a_real_round_and_cap_switches_off(rt):
    rt.set_autopilot(True)
    rt.answers = [NOTICE, "Runde erledigt."]
    for _ in range(2):
        rt.state.autopilot["sleep_until"] = None
        rt.last_turn_end = 0
        run_round(rt)
    assert rt.state.autopilot["limit_hits"] == 0 and rt.state.autopilot["rounds"] == 1
    rt.answers = [NOTICE] * runtime.AUTOPILOT_MAX_LIMIT_HITS
    for _ in range(runtime.AUTOPILOT_MAX_LIMIT_HITS):
        rt.state.autopilot["sleep_until"] = None
        rt.last_turn_end = 0
        run_round(rt)
    assert not rt.state.autopilot["on"]


def test_model_blocked_switches_off(rt):
    rt.set_autopilot(True)
    rt.answers = ["Opus needs extra usage credits · switch to another model or manage usage credits"]
    run_round(rt)
    assert not rt.state.autopilot["on"]


def test_autopilot_waits_while_paused(rt):
    rt.set_autopilot(True)
    rt.state.containers_paused = {"at": 1e10 - 60, "hinted": False}
    assert run_round(rt) is None
    assert not rt.prompts
    rt.state.containers_paused = {}
    assert run_round(rt) == "round"


def test_set_containers_paused_and_survives_reload(rt, monkeypatch):
    from agent_team.chat import containers
    seen = []

    def fake_pause(owner, on, run=None):
        seen.append((owner, on))
        return {"done": ["a", "b"], "skipped": []}

    monkeypatch.setattr(containers, "pause", fake_pause)
    res = asyncio.run(rt.set_containers_paused(True))
    assert res["done"] == ["a", "b"] and res["paused"]["at"]
    assert seen[0][0].project == "demo" and seen[0][0].chat == "demo-research" and seen[0][1] is True
    assert rt.info()["live"]["containers_paused"]["at"] == rt.state.containers_paused["at"]
    notes = [e["text"] for e in chatlog.read_events(rt.ch.id) if e["type"] == "system"]
    assert "⏸ Container pausiert (2)" in notes

    again = runtime.ChannelRuntime(rt.ch, None)
    assert again.state.containers_paused["at"] == rt.state.containers_paused["at"]
    res = asyncio.run(again.set_containers_paused(False))
    assert seen[-1][1] is False and res["paused"] is None
    assert again.state.containers_paused == {} and again.info()["live"]["containers_paused"] is None
    notes = [e["text"] for e in chatlog.read_events(rt.ch.id) if e["type"] == "system"]
    assert "▶ Container fortgesetzt (2)" in notes


def test_pause_without_containers_keeps_state_empty(rt, monkeypatch):
    from agent_team.chat import containers
    monkeypatch.setattr(containers, "pause", lambda owner, on, run=None: {"done": [], "skipped": []})
    res = asyncio.run(rt.set_containers_paused(True))
    assert res["paused"] is None and rt.state.containers_paused == {}


def test_long_pause_hint_once(rt):
    rt.state.containers_paused = {"at": 1000.0, "hinted": False}
    assert not rt.pause_hint(now=1000.0 + runtime.PAUSE_HINT_S - 1)
    assert rt.pause_hint(now=1000.0 + runtime.PAUSE_HINT_S + 1)
    assert not rt.pause_hint(now=1000.0 + 3 * runtime.PAUSE_HINT_S)
    notes = [e["text"] for e in chatlog.read_events(rt.ch.id) if e["type"] == "system"]
    assert notes.count("Container seit 2 h pausiert — Datenbankverbindungen können abbrechen.") == 1
    assert json.loads(rt.state_path.read_text())["containers_paused"]["hinted"] is True


def test_pause_runs_docker_off_loop_but_saves_on_loop(rt, monkeypatch):
    import threading
    from agent_team.chat import containers
    where = {}

    def fake_pause(owner, on, run=None):
        where["pause"] = threading.get_ident()
        return {"done": ["a"], "skipped": []}

    orig_save = rt._save

    def save():
        where["save"] = threading.get_ident()
        orig_save()

    monkeypatch.setattr(containers, "pause", fake_pause)
    monkeypatch.setattr(rt, "_save", save)
    asyncio.run(rt.set_containers_paused(True))
    assert where["pause"] != threading.get_ident() and where["save"] == threading.get_ident()
