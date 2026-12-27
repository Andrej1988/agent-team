"""A worker with a real git layout, a fake tasks API and a fake agent."""

from __future__ import annotations

import json
from types import SimpleNamespace

from agent_team.worker import suites, test_gate, worker, workspace

from test_workspace import ENV, make_repo

GREEN = "echo '3 passed in 1s'"


def section(verdict="pass", summary="fertig", **more) -> str:
    return "# Stage result\n```json\n" + json.dumps({"verdict": verdict, "summary": summary, **more}) + "\n```"


class Kit:
    """``agent(cwd)`` is what the agent does; ``runs`` its prompts;
    ``done`` / ``failed`` what the backend got; ``notes`` the chat notices."""

    def __init__(self, tmp_path, monkeypatch, suite=GREEN):
        self.tmp, self.mp = tmp_path, monkeypatch
        make_repo(tmp_path / "system" / "app", {"a.py": "x = 1\n"})
        make_repo(tmp_path / "system" / "lib", {"b.py": "y = 1\n"})
        monkeypatch.setenv("HOME", str(tmp_path))
        for k, v in ENV.items():
            monkeypatch.setenv(k, v)
        self.ws = workspace.Layout(tmp_path / "system", tmp_path / "wt" / "proj", tmp_path / "control")
        self.live = tmp_path / "system"
        self.count = tmp_path / "suite-runs"
        self.task = {"id": 7, "title": "Aufgabe", "details": "", "repos": ["app", "lib"], "status": "running"}
        self.stages: list[dict] = []
        self.runs, self.done, self.failed, self.notes, self.events = [], [], [], [], []
        self.resumed, self.dead = [], False
        self.agent = lambda cwd: None
        self.result = section()
        for k, v in dict(WS=self.ws, CWD=str(self.live), FINAL_ROLE="reviewer", CODE_ONLY_ROLES=set(),
                         _gc_snapshot=lambda *a: None, _notify_task=self._notify,
                         _run_agent_session=self._session, COMPLETE_RETRY_S=(0, 0)).items():
            monkeypatch.setattr(worker, k, v)
        monkeypatch.setattr(worker.monitor_control, "CONTROL_DIR", tmp_path / "control")
        monkeypatch.setattr(workspace, "share_memory", lambda *a: False)
        monkeypatch.setattr(test_gate, "RETRY_LATER_S", 0)
        monkeypatch.setattr(suites, "HISTORY_FILE", None)
        monkeypatch.setattr(suites, "MEMORY_FILE", None)
        self.api = SimpleNamespace(
            list_stages=lambda tid: self.stages, get_task=lambda tid: self.task,
            stage_complete=lambda tid, seq, att, text, ev=None: self.done.append(
                SimpleNamespace(seq=seq, text=text, ev=ev or {})),
            stage_fail=lambda tid, seq, att, err: self.failed.append(err),
            set_stage_session=lambda *a: None,
            append_event=lambda tid, kind, ev: self.events.append(ev.get("text") or ""),
            TasksApiError=worker.tasks_api.TasksApiError)
        monkeypatch.setattr(worker, "tasks_api", self.api)
        self.suite(suite)

    def suite(self, cmd: str, limit: float = 60, **more) -> None:
        cfg = {"app": suites.Suite("app", f"cd {{repo}}; echo x >> {self.count}; {cmd}", limit, **more)} if cmd else {}
        self.mp.setattr(worker, "SUITES", cfg)
        self.mp.setattr(worker, "_suites", lambda: cfg)

    def suite_runs(self) -> int:
        return len(self.count.read_text().split()) if self.count.exists() else 0

    def _notify(self, tid, title, text, buttons=None, once=False):
        self.notes.append(SimpleNamespace(
            title=title, text=text, buttons=[b["data"].split(":")[0] for row in buttons or [] for b in row]))

    async def _session(self, task, *, prompt, options, complete_fn, fail_fn, **kw):
        self.runs.append(prompt)
        self.resumed.append(options.resume)
        if self.dead and options.resume:
            assert kw["raise_dead_resume"]
            raise worker.DeadResume("no conversation found")
        self.agent(options.cwd)
        try:
            complete_fn(task["id"], self.result)
        except Exception as e:  # noqa: BLE001 — as the real one does
            fail_fn(task["id"], str(e))
        return self.result, self.result

    def plan(self, *roles, running=1) -> dict:
        """The task's stages; those before ``running`` are done."""
        self.stages = [{"seq": i, "role": r, "kind": "implement", "goal": "", "attempt": 1,
                        "status": "done" if i < running else "running" if i == running else "pending"}
                       for i, r in enumerate(roles, 1)]
        return self.stages[running - 1]
