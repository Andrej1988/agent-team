"""A scout that reads what strangers wrote: no shell, no trace of the text left
behind, and its ideas carry their origin (worker/scouts.py)."""

from __future__ import annotations

import asyncio
import json
import types
import time

import pytest

from agent_team import guard
from agent_team.worker import lead, pipeline, scouts, worker

PROPOSAL = '# Proposals\n```json\n[{"title": "Filter merken", "details": "api_key=abcd1234efgh5678 fehlt"}]\n```'


@pytest.fixture()
def run(tmp_path, monkeypatch):
    scouts._running.clear()
    team, control = tmp_path / "team", tmp_path / "control"
    (team / "scouts").mkdir(parents=True)
    (team / "scouts" / "box.md").write_text("ASSIGNMENT")
    script = team / "scouts" / "box.sh"
    script.write_text('env | grep ^SCOUT_ > "$SCOUT_OUT"\n')
    monkeypatch.setattr(scouts.pipeline, "load_role", lambda r: types.SimpleNamespace(body="P"))
    monkeypatch.setattr(scouts.tasks_api, "list_tasks", lambda *a: [])
    r = types.SimpleNamespace(control=control, script=script, made=[], notes=[], agent=[], seen="", text=PROPOSAL, error=None,
                              folder=control / "scouts" / "box")
    monkeypatch.setattr(scouts.tasks_api, "create_task", lambda *a, **k: r.made.append((a, k)) or {"id": len(r.made), **k})
    monkeypatch.setattr(scouts, "_notify", lambda base, ch, title, text, src: r.notes.append((title, text)))

    async def agent(prompt, *a, **k):
        r.agent.append((prompt, k))
        r.seen = "".join(f.read_text() for f in r.folder.glob("input_*"))
        if r.error:
            raise r.error
        return r.text, {}
    monkeypatch.setattr(scouts, "_run_agent", agent)

    def go(manual=False, **options):
        scout = {"id": "box", "channel": "c", "prepare": "box.sh", "outside": True, **options}
        asyncio.run(scouts.run_scout(scout, team, control, "x", str(tmp_path), "http://api", manual))
        return scouts.load_state(control, "box")
    r.go = go
    return r


def test_the_worker_marks_the_task_not_the_model(run):
    run.text = PROPOSAL.replace('"title"', '"origin": null, "title"', 1)
    run.go()
    (args, kw), = run.made
    assert kw == {"origin": "outside"} and args[0] == "Filter merken"
    run.go(outside=False)
    assert run.made[1][1] == {}


def test_secrets_are_cut_everywhere(run):
    run.text = PROPOSAL.replace("Filter merken", "Filter password=hunter2hunter2")
    state = run.go(post_report=True)
    said = json.dumps([run.made, run.notes, state], ensure_ascii=False)
    assert "abcd1234efgh5678" not in said and "hunter2hunter2" not in said and "<redacted>" in said


@pytest.mark.parametrize("ends", ["fine", "error", "no block", "leftover"])
def test_nothing_of_the_text_stays(run, ends):
    if ends == "leftover":      # the worker was stopped in the middle of an earlier run
        run.folder.mkdir(parents=True)
        (run.folder / "input_20200101T000000Z.log").write_text("alt")
    if ends == "no block":
        run.text = "nichts"
    if ends == "error":
        run.error = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            run.go()
    else:
        run.go()
    assert "SCOUT_SINCE" in run.seen and "alt" not in run.seen
    assert not list(run.folder.glob("*")) and not (run.control / "scouts" / "box.last.md").exists()


def test_nothing_stays_when_prepare_fails(run):
    run.script.write_text('echo text > "$SCOUT_OUT"; exit 3\n')
    with pytest.raises(RuntimeError):
        run.go()
    assert not list(run.folder.glob("*")) and not run.agent


@pytest.mark.parametrize("options, said", [({}, True), ({"tools": ["Read"], "outside": False}, True), ({"outside": False}, False)])
def test_the_script_knows_that_no_shell_will_read_it(run, monkeypatch, options, said):
    """A script can refuse to fetch for a worker that does not know the setting."""
    monkeypatch.setenv("SCOUT_READ_ONLY", "1")      # only the setting counts
    run.go(**options)
    assert ("SCOUT_READ_ONLY=1" in run.seen) is said


def test_a_web_app_without_the_mark_gets_no_task(run, monkeypatch):
    """An older one drops ``origin``; the task would pass for an ordinary idea."""
    closed = []
    monkeypatch.setattr(scouts.tasks_api, "create_task", lambda *a, **k: {"id": 5})
    monkeypatch.setattr(scouts.tasks_api, "close_task", lambda *a: closed.append(a[0]))
    with pytest.raises(RuntimeError, match="origin"):
        run.go()
    state = scouts.load_state(run.control, "box")
    assert closed == [5] and "origin" in state["last_error"] and not state.get("last_run")
    monkeypatch.setattr(scouts.tasks_api, "list_tasks", lambda *a: [{"id": 1, "status": "new", "title": "t"}])
    run.agent.clear()
    with pytest.raises(RuntimeError, match="origin"):
        run.go()
    assert not run.agent        # seen before the run, where there is a task to tell by


def _similar(origin):
    return scouts.tasks_api.TasksApiError("409", 409, {"similar": [
        {"id": 3, "title": "Filter", "status": "new", "origin": origin}]})


def test_like_an_inner_task_it_still_gets_its_own(run, monkeypatch):
    made = []

    def create(*a, **k):
        made.append((a, k))
        if not k.get("allow_similar"):
            raise _similar(None)
        return {"id": 8, "origin": "outside"}
    monkeypatch.setattr(scouts.tasks_api, "create_task", create)
    run.go()
    (_, first), (args, second) = made
    assert "allow_similar" not in first and second == {"origin": "outside", "allow_similar": True}
    assert "Ähnlich: #3" in args[1]
    assert len(run.notes) == 1 and "#8" in run.notes[0][1] and "#3" in run.notes[0][1]


def test_a_repeat_from_outside_is_named_without_its_text(run, monkeypatch):
    def create(*a, **k):
        raise _similar("outside")
    monkeypatch.setattr(scouts.tasks_api, "create_task", create)
    run.go()
    (_, text), = run.notes
    assert "#3" in text and "fehlt" not in text and "ergänze" not in text
    run.notes.clear()
    run.go(outside=False)
    assert "fehlt" in run.notes[0][1] and "ergänze" in run.notes[0][1]


def test_strangers_titles_forbid_no_finding(run, monkeypatch):
    rows = {None: [{"id": 7, "status": "new", "title": "Login offen", "origin": "outside"}],
            "closed": [{"id": 6, "status": "closed", "title": "Login alt", "origin": "outside",
                        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}]}
    monkeypatch.setattr(scouts.tasks_api, "list_tasks", lambda st=None: rows.get(st, []))
    run.go()
    (run.control / "scouts" / "other.json").write_text(json.dumps({"proposed": ["Eigener Fund"]}))
    run.go()
    assert "- Filter merken" in run.agent[1][0] and scouts.FROM_OUTSIDE_NOTE not in run.agent[1][0]
    (run.control / "scouts" / "box.json").rename(run.control / "scouts" / "feedback.json")
    run.go(outside=False)
    prompt = run.agent[2][0]
    assert "- Filter merken" not in prompt and "- Eigener Fund" in prompt
    assert "- #7 [new, from outside] Login offen" in prompt and "- #6 [closed, from outside] Login alt" in prompt
    assert scouts.FROM_OUTSIDE_NOTE in prompt


def test_other_scouts_keep_their_inputs(run):
    run.go(outside=False)
    assert len(list(run.folder.glob("input_*"))) == 1 and (run.control / "scouts" / "box.last.md").exists()


def test_an_empty_input_means_nothing_new(run):
    run.script.write_text(': > "$SCOUT_OUT"\n')
    state = run.go()
    assert not run.agent and not run.made and not run.notes
    assert time.time() - state["last_run"] < 60 and not scouts.due({"every_hours": 24}, state, time.time())
    run.go(manual=True)         # the user tapped: say so
    assert not run.agent and len(run.notes) == 1 and "Nichts Neues" in run.notes[0][1]


def test_the_windows_leave_no_gap(run, monkeypatch):
    seen = lambda: dict(x.split("=", 1) for x in run.seen.split())  # noqa: E731
    clock = [1_000_000.0]
    monkeypatch.setattr(scouts.time, "time", lambda: clock[0])

    def slow(*a, **k):
        clock[0] += 600         # what comes in while it runs belongs to the next window
        return {"id": 1, **k}
    monkeypatch.setattr(scouts.tasks_api, "create_task", slow)
    run.go()
    first = seen()
    clock[0] += 86400
    run.error = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        run.go()
    run.error = None
    clock[0] += 3600
    run.go()
    assert seen()["SCOUT_SINCE"] == first["SCOUT_NOW"]     # not its end, and not the failed run


def test_a_tap_reaches_the_script(run):
    run.go()
    assert "SCOUT_MANUAL" not in run.seen
    run.go(manual=True)
    assert "SCOUT_MANUAL=1" in run.seen


def test_tick_says_whether_it_was_a_tap(tmp_path, monkeypatch):
    scouts._running.clear()
    got = []

    async def fake(s, team_dir, control, label, cwd, api_base, manual=False):
        got.append(manual)
    monkeypatch.setattr(scouts, "run_scout", fake)
    monkeypatch.setattr(scouts, "_budget_ok", lambda base: (True, ""))

    async def go():
        bg = set()
        scouts.tick({"scouts": [{"id": "box"}]}, tmp_path, tmp_path, "x", str(tmp_path), "http://api", bg)
        await asyncio.gather(*bg)
    asyncio.run(go())
    (tmp_path / "scouts" / "box.run").write_text("1")
    asyncio.run(go())
    assert got == [False, True]


# ---- no shell -----------------------------------------------------------------

def test_strangers_text_never_meets_a_shell(run):
    run.go()
    assert run.agent[0][1]["read_only"] == ["Read", "Grep", "Glob"]      # also without `tools`
    assert run.agent[0][1]["folder"] == run.folder
    run.go(tools=["Read"])
    assert run.agent[1][1]["read_only"] == ["Read"]
    run.go(outside=False)
    assert "read_only" not in run.agent[2][1]


@pytest.mark.parametrize("options", [{"tools": ["Read", "Bash"]}, {"tools": "Read"}, {"tools": []}, {"browser": True},
                                     {"tools": ["Read"], "outside": False, "browser": "shared"}])
def test_a_setting_that_would_open_it_stops_the_run(run, options):
    with pytest.raises(ValueError):
        run.go(**options)
    assert not run.agent


def _command(monkeypatch, tmp_path, **k):
    seen = {}

    class Proc:
        returncode = 0

        async def communicate(self, data):
            return b'{"type":"result","result":"ok"}\n', b""

    async def fake_exec(*cmd, **kw):
        seen["cmd"] = list(cmd)
        return Proc()
    monkeypatch.setattr(scouts.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(scouts.usage, "forward", lambda *a, **k: None)
    asyncio.run(scouts._run_agent("p", None, str(tmp_path), **k))
    return seen["cmd"]


def test_the_cli_gets_the_locks(monkeypatch, tmp_path):
    cmd = _command(monkeypatch, tmp_path, read_only=["Read", "Grep"], folder=tmp_path / "in")
    after = lambda flag: cmd[cmd.index(flag) + 1]  # noqa: E731
    assert after("--tools") == "Read,Grep" and after("--add-dir") == str(tmp_path / "in")
    assert {"--restricted", "--strict-mcp-config", "--no-session-persistence"} <= set(cmd)
    assert "--dangerously-skip-permissions" not in cmd and after("--permission-mode") == "dontAsk"
    settings = json.loads(after("--settings"))
    assert settings["permissions"]["deny"] == ["Read(//**/.env*)", "Read(//**/*.env)", "Read(//proc/**)"]
    assert settings["hooks"] == json.loads(guard.cli_settings())["hooks"]


def test_other_runs_stay_as_they_were(monkeypatch, tmp_path):
    cmd = _command(monkeypatch, tmp_path)
    assert "--dangerously-skip-permissions" in cmd
    assert not {"--tools", "--restricted", "--no-session-persistence"} & set(cmd)


# ---- later runs know it --------------------------------------------------------

def _task(origin):
    return {"id": 7, "title": "Filter", "details": "Text", "prio": 2, "repos": [], "status": "new", "plan": {}, "origin": origin}


def test_every_assignment_says_it(monkeypatch):
    role = pipeline.Role(**{**pipeline.load_role("reviewer").__dict__})
    stage = {"seq": 1, "role": "reviewer", "kind": role.kind, "goal": "g", "status": "running", "attempt": 1}
    for origin, said in (("outside", 1), (None, 0)):
        t = _task(origin)
        for prompt in (worker._format_task_prompt(t), pipeline.build_plan_prompt(t, [], []),
                       pipeline.build_stage_prompt(t, stage, [stage], role)):
            assert prompt.count(pipeline.OUTSIDE_NOTE) == said
            if said:
                assert prompt.index(pipeline.OUTSIDE_NOTE) < prompt.index("### Details")


def test_the_lead_sees_it_and_hands_it_on(monkeypatch):
    assert "Nutzer-Feedback" in lead._line(_task("outside")) and "Nutzer-Feedback" in lead._backlog_line(_task("outside"))
    assert "Nutzer-Feedback" not in lead._line(_task(None))
    made = []
    monkeypatch.setattr(lead.tasks_api, "create_task", lambda *a, **k: made.append(k) or {"id": 9})
    asyncio.run(lead._create_follow_ups("lead", [{"from": 7, "title": "t", "details": "d", "prio": 2, "repos": [], "covers": []}], 3))
    assert made == [{"from_task": 7}]
