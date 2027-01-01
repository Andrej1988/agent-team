"""Releases the autopilot started: back to the old images unless all is well."""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("claude_agent_sdk")  # chat/worker image only
from agent_team.tasks import stage_result  # noqa: E402
from agent_team.worker import affected, pipeline, release_watch as rw, worker  # noqa: E402
from agent_team.worker.docker_gc import L_CHAT, L_PROJECT, L_TASK  # noqa: E402

from docker_kit import ps  # noqa: E402
from stage_kit import Kit, section  # noqa: E402

ROOT = "/srv/demo"
IMAGE = {rw.LABEL + "project": "p", rw.LABEL + "service": "svc-fetch"}      # what compose writes into an image it builds
OWN_RUN = {**IMAGE, rw.LABEL + "oneoff": "True"}                            # and a service on what it starts itself


def ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


class Docker:
    """Containers of two services that share one tag, one from elsewhere."""

    def __init__(self):
        self.tags = {"data:latest": "sha256:old", "web:1": "sha256:web"}
        self.n, self.calls, self.refuse, self.after, self.bots = 0, [], "", {}, 0
        self.bot = {L_PROJECT: "demo"}              # what the proxy adds to those a service starts
        self.others: list[tuple[str, dict]] = []    # (name, labels) of what runs besides
        self.c = {}
        for name, ref, img, where in (("fetch", "data:latest", "sha256:old", ROOT + "/data"), ("web", "web:1", "sha256:web", ROOT),
                                      ("other", "x:1", "sha256:x", "/srv/demolition")):
            self.up(name, ref, img, where)

    def up(self, name, ref=None, img=None, where=None, **state):
        self.n += 1
        old = self.c.get(name)
        ref = ref or old["Config"]["Image"]
        self.c[name] = {"Id": f"id{self.n}", "Name": "/" + name, "Image": img or self.tags[ref], "RestartCount": 0,
                        "Created": ago(0 if old else 40), "State": {"Status": "running", **state},
                        "Config": {"Image": ref, "Labels": old["Config"]["Labels"] if old else {
                            rw.LABEL + "project": "p", rw.LABEL + "service": "svc-" + name,
                            rw.LABEL + "project.working_dir": where, rw.LABEL + "project.config_files": where + "/c.yml"}}}

    def deploy(self, name="fetch", **state):
        self.tags["data:latest"] = "sha256:new"
        self.up(name, **state)

    def __call__(self, cmd):
        self.calls.append(cmd)
        out, code = "", 0
        if self.refuse and self.refuse in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 1, "", "refused")
        if cmd[1] == "ps":
            out = ps(cmd, [*((c["Id"], c["Name"][1:], c["Config"]["Labels"], c["State"]["Status"]) for c in self.c.values()),
                           *((f"bot{i}", f"bot-{i}", {**OWN_RUN, **self.bot}, "running" if i < self.bots else "exited")
                             for i in range(28 if self.bots else 0)),
                           *((name, name, labels, "running") for name, labels in self.others)])
        elif cmd[1:3] == ["container", "inspect"]:
            out = json.dumps([c for c in self.c.values() if c["Id"] in cmd])
        elif cmd[1:3] == ["image", "inspect"]:
            out, code = (json.dumps([{"Id": self.tags[cmd[3]]}]), 0) if cmd[3] in self.tags else ("", 1)
        elif cmd[1] == "tag":
            self.tags[cmd[3]] = cmd[2]
        elif cmd[1] == "compose":
            self.up(cmd[-1].removeprefix("svc-"), **self.after)
        return subprocess.CompletedProcess(cmd, code, out, "")


@pytest.fixture()
def d(tmp_path, monkeypatch):
    monkeypatch.setattr(rw, "OWN", "demo")
    d = Docker()
    d.path = tmp_path / "releases" / "7-4.json"
    d.waits = []
    d.begin = lambda: rw.begin(d.path, [ROOT, ""], d)
    d.finish = lambda outcome="pass", ours=None: rw.finish(d.path, [ROOT, ""], outcome, d, d.waits.append, ours)
    d.begin()
    return d


def test_a_good_release_is_left_alone(d):
    assert set(json.loads(d.path.read_text())["before"]) == {"fetch", "web"}    # not the one from elsewhere
    d.deploy()
    assert d.finish() == {"ok": True, "rolled_back": [], "text": "Alle Dienste laufen."}
    assert sum(d.waits) >= rw.SETTLE_S and d.c["fetch"]["Image"] == "sha256:new" and not d.path.exists()


@pytest.mark.parametrize("state,why", [
    (dict(Status="restarting"), "läuft nicht"), (dict(Status="exited"), "läuft nicht"),
    (dict(Health={"Status": "unhealthy"}), "krank"), (dict(Health={"Status": "starting"}), "nicht gesund")])
def test_a_broken_service_brings_the_old_image_back(d, state, why):
    d.deploy(**state)
    r = d.finish()
    assert (sum(d.waits) > 200) is (why == "nicht gesund")     # only a service still starting gets the long wait
    assert not r["ok"] and why in r["text"] and r["rolled_back"] == ["fetch"] and "laufen wieder alle Dienste" in r["text"]
    assert d.c["fetch"]["Image"] == "sha256:old" and d.tags["data:latest"] == "sha256:old" and d.c["web"]["Id"] == "id2"
    up = next(c for c in d.calls if c[1] == "compose")
    assert up == ["docker", "compose", "-p", "p", "--project-directory", ROOT + "/data", "-f", ROOT + "/data/c.yml",
                  "up", "-d", "--no-deps", "--no-build", "--force-recreate", "svc-fetch"]


@pytest.mark.parametrize("outcome", ["fail", "blocked", "crashed"])
def test_the_agents_failure_is_enough(d, outcome):
    d.deploy()
    r = d.finish(outcome)
    assert not r["ok"] and r["rolled_back"] == ["fetch"] and "Live-Ordner" in r["text"]


def test_nothing_was_rolled_out(d):
    r = d.finish("fail")
    assert not r["ok"] and r["rolled_back"] == [] and "nichts zurückzusetzen" in r["text"]


def test_gone_service_comes_back(d):
    del d.c["web"]
    up = d.up
    d.up = lambda name, **kw: up(name, "web:1", "sha256:web", ROOT, **kw)
    r = d.finish()
    assert not r["ok"] and r["rolled_back"] == ["web"] and "web" in d.c


def test_a_failed_way_back_is_said(d):
    d.deploy(Status="exited")
    d.refuse = "docker compose"
    r = d.finish()
    assert not r["ok"] and "ACHTUNG, Zurücksetzen gescheitert" in r["text"] and r["rolled_back"] == []
    d2 = d.finish()      # and without its notes it never says "good"
    assert not d2["ok"] and "nicht prüfen" in d2["text"]


def test_the_old_image_does_not_run_either(d):
    d.deploy(Status="exited")
    d.after = dict(Status="exited")
    assert "danach noch nicht in Ordnung: fetch" in d.finish()["text"]


def test_a_service_that_was_down_before_is_not_ours(d):
    d.c["web"]["State"]["Status"] = "exited"
    d.path.unlink()
    d.begin()
    assert d.finish()["ok"]


def test_waiting_keeps_the_way_back_but_not_over_others(d):
    d.deploy()
    assert d.finish("wait")["ok"] and d.path.exists()
    d.begin()
    assert json.loads(d.path.read_text())["before"]["fetch"]["image"] == "sha256:old"
    d.finish("wait")
    d.tags["web:1"] = "sha256:web2"     # somebody else rolled this out meanwhile
    d.up("web")
    d.begin()
    assert d.finish("fail")["rolled_back"] == ["fetch"] and d.c["web"]["Image"] == "sha256:web2"


def test_services_sharing_a_tag_with_different_images(d):
    d.up("late", "data:latest", "sha256:older", ROOT + "/data")
    d.path.unlink()
    d.begin()
    d.deploy()
    d.up("late")
    d.finish("fail")
    assert (d.c["late"]["Image"], d.c["fetch"]["Image"], d.tags["data:latest"]) == ("sha256:older", "sha256:old", "sha256:old")


def test_docker_away_for_a_moment(d):
    d.deploy(Status="exited")
    d.refuse = "docker ps"
    d.waits = type("W", (list,), {"append": lambda self, s: setattr(d, "refuse", "")})()
    real = rw.finish(d.path, [ROOT], "pass", d, d.waits.append)
    assert real["rolled_back"] == ["fetch"]


def test_what_restarts_by_design_is_no_failure(d):
    d.c["web"]["RestartCount"] = 186    # in 40 hours: its job ends and starts anew
    d.path.unlink()
    d.begin()
    d.c["web"].update(RestartCount=189, State={"Status": "restarting"})
    d.deploy()
    assert d.finish()["ok"]
    d.begin()
    d.up("web")
    d.c["web"]["RestartCount"] = 1      # made anew: its job ended once meanwhile
    assert d.finish()["ok"]
    d.c["web"].update(RestartCount=186, Created=ago(40))
    d.begin()
    d.up("web")
    d.c["web"]["RestartCount"] = 2      # twice within the look
    assert "web startet immer wieder neu" in d.finish()["text"]


@pytest.mark.parametrize("before", [0, 3])
def test_a_new_version_that_keeps_crashing_is_seen_whatever_the_old_one_did(d, before):
    """Three restarts weeks ago, while the database was away, are no design."""
    d.c["fetch"]["RestartCount"] = before
    d.path.unlink()
    d.begin()
    d.deploy()
    naps = []

    def sleep(s):       # it falls over every half a minute
        naps.append(s)
        d.c["fetch"]["RestartCount"] = int(sum(naps) // 30)
    out = rw.finish(d.path, [ROOT, ""], "pass", d, sleep, ["fetch"])
    assert not out["ok"] and "fetch startet immer wieder neu" in out["text"]


@pytest.mark.parametrize("restarts", [1, 186])
def test_after_the_way_back_only_what_was_put_back_must_be_new(d, restarts):
    d.c["web"]["RestartCount"] = restarts
    d.path.unlink()
    d.begin()
    d.deploy()
    assert stage_result.ALL_BACK in d.finish("fail", ours=["fetch"])["text"]


def test_what_somebody_else_rolled_out_meanwhile_stays(d):
    d.deploy()
    d.tags["web:1"] = "sha256:theirs"
    d.up("web", Status="exited")
    out = d.finish("fail", ours=["fetch"])
    assert out["rolled_back"] == ["fetch"] and d.c["web"]["Image"] == "sha256:theirs"
    assert "Nicht zurückgesetzt, weil nicht Teil dieses Rollouts: web" in out["text"] and "läuft nicht" not in out["text"]


def test_somebody_elses_trouble_does_not_fail_a_good_release(d):
    d.deploy()
    d.tags["web:1"] = "sha256:theirs"
    d.up("web", Status="exited")
    assert d.finish(ours=["fetch"])["ok"] and d.c["fetch"]["Image"] == "sha256:new"


def test_an_unchanged_service_that_fell_over_counts_whoever_owns_it(d):
    d.deploy()
    d.c["web"]["State"] = {"Status": "exited"}
    out = d.finish(ours=["fetch"])
    assert not out["ok"] and "web läuft nicht" in out["text"] and out["rolled_back"] == ["fetch"]
    assert sum(d.waits) > 200       # somebody may just be replacing it


def test_a_service_of_somebody_else_that_is_gone_is_said_but_not_started(d):
    d.deploy()
    del d.c["web"]
    out = d.finish(ours=["fetch"])
    assert not out["ok"] and "web fehlt" in out["text"] and out["rolled_back"] == ["fetch"] and "web" not in d.c


@pytest.mark.parametrize("more", [
    {L_PROJECT: "demo"}, {},                                        # with the Docker proxy, without one
    {L_PROJECT: "demo", L_TASK: "8"}, {L_PROJECT: "demo", L_CHAT: "research"}])     # an agent built the image
def test_containers_a_service_started_itself_are_counted(d, more):
    d.bots, d.bot = 28, more
    d.path.unlink()
    d.begin()
    d.deploy()
    d.bots = 14
    assert d.finish()["ok"]
    d.bots = 28
    d.begin()
    d.tags["data:latest"] = "sha256:newer"
    d.up("fetch")
    d.bots = 13
    out = d.finish()
    assert not out["ok"] and "nur noch 13 von 28" in out["text"] and out["rolled_back"] == ["fetch"]
    assert stage_result.ALL_BACK not in out["text"] and out["text"].count("nur noch 13 von 28") == 2      # nobody started them again


@pytest.mark.parametrize("name,labels", [
    ("calc", IMAGE),                                                # by hand, from an image of ours or of another project
    ("calc", {**IMAGE, L_PROJECT: "demo"}), ("calc", {**IMAGE, L_PROJECT: "demo", L_TASK: "8"}),        # by an agent
    ("compose-run", {**OWN_RUN, rw.LABEL + "project.working_dir": "/srv/demo/data"}),
    ("bot", {**OWN_RUN, L_PROJECT: "other"}), ("task-8-bot", {**OWN_RUN, L_PROJECT: "demo"}), ("x", {rw.LABEL + "oneoff": "True"})])
def test_what_somebody_runs_from_an_image_is_no_service_that_went_missing(d, name, labels):
    d.others = [(f"{name}-{i}", labels) for i in range(7)]
    d.path.unlink()
    d.begin()
    d.deploy()
    d.others = d.others[:2]
    assert d.finish() == {"ok": True, "rolled_back": [], "text": "Alle Dienste laufen."}


def test_docker_away_while_the_started_containers_are_counted(d):
    d.bots = 28
    d.path.unlink()
    d.begin()
    d.deploy()
    away = []

    def run(cmd):
        if cmd[1] == "ps" and "-a" not in cmd and not away:
            away.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, "", "refused")
        return d(cmd)
    assert rw.finish(d.path, [ROOT, ""], "pass", run, d.waits.append, ["fetch"])["ok"] and away


def test_the_worker_says_whose_containers_are_ours():
    assert rw.OWN == worker.PROJECT_ID != ""


def test_another_projects_container_is_not_looked_at(d):
    d.c["fetch"]["Config"]["Labels"][L_PROJECT], d.c["web"]["Config"]["Labels"][L_PROJECT] = "demo", "other"
    assert list(rw.services([ROOT], d)) == ["fetch"]


def test_no_services_no_release(tmp_path):
    d = Docker()
    with pytest.raises(rw.Unreadable):
        rw.begin(tmp_path / "x.json", ["/elsewhere"], d)


# ---- in the stage ---------------------------------------------------------------

@pytest.fixture()
def kit(tmp_path, monkeypatch):
    kit = Kit(tmp_path, monkeypatch)
    kit.docker = Docker()
    monkeypatch.setattr(worker, "_service_roots", lambda: [ROOT])
    begin, finish, services = rw.begin, rw.finish, rw.services
    monkeypatch.setattr(rw, "begin", lambda path, roots: begin(path, roots, kit.docker))
    monkeypatch.setattr(rw, "finish", lambda path, roots, outcome, ours: finish(path, roots, outcome, kit.docker, lambda s: None, ours))
    monkeypatch.setattr(rw, "services", lambda roots, run=kit.docker: services(roots, run))
    kit.task["repos"] = ["data"]
    kit.seen = {}       # what affected.look says
    monkeypatch.setattr(affected, "look", lambda files, roots, images=None, down=False: kit.seen)
    return kit


def release(kit, by="autopilot"):
    stage = {**kit.plan("implementation-engineer", "integration-ops", running=2), "released_by": by}
    asyncio.run(worker.stage_one(kit.task, stage))


def test_stage_passes_with_proof(kit):
    kit.agent = lambda cwd: kit.docker.deploy()
    release(kit)
    assert kit.done[0].ev["release"]["ok"] and pipeline.AUTO_RELEASE_RULES in kit.runs[0]


def test_stage_is_rolled_back(kit):
    kit.agent, kit.result = lambda cwd: kit.docker.deploy(), section("fail")
    release(kit)
    assert kit.done[0].ev["release"]["rolled_back"] == ["fetch"]


def test_a_correction_without_proof_is_rolled_back(kit):
    kit.agent = lambda cwd: kit.docker.deploy()
    plan = kit.plan
    kit.plan = lambda *a, **k: (plan(*a, **k), kit.stages[0].update(
        findings=[{"id": "DAT-2", "severity": "high", "text": "x", "resolved": False, "by_release": True}]))[0]
    release(kit)
    assert kit.done[0].ev["release"]["rolled_back"] == ["fetch"] and "- DAT-2: x" in kit.runs[0]


def test_a_correction_shown_only_later_stays_live(kit):
    from datetime import datetime, timedelta
    when = (datetime.now(stage_result.BERLIN) + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M")
    kit.agent = lambda cwd: kit.docker.deploy()
    kit.result = "# Stage result\n```json\n" + json.dumps({"verdict": "pass", "summary": "ok", "findings": [
        {"id": "DAT-2", "severity": "high", "text": "x", "resolved": False, "proof_from": when}]}) + "\n```"
    plan = kit.plan
    kit.plan = lambda *a, **k: (plan(*a, **k), kit.stages[0].update(
        findings=[{"id": "DAT-2", "severity": "high", "text": "x", "resolved": False, "by_release": True}]))[0]
    release(kit)
    assert kit.done[0].ev["release"]["ok"] and kit.docker.c["fetch"]["Image"] == "sha256:new"
    assert pipeline.PROOF_LATER_RULE in kit.runs[0]


def test_only_the_services_of_the_release_are_its_own(kit):
    assert worker._our_services(kit.task, {}) == {"fetch"}
    assert worker._our_services(kit.task, {"goal": "svc-web neu bauen."}) == {"fetch", "web"}
    assert worker._our_services({**kit.task, "repos": []}, {"goal": "Rollt `web` aus, nicht web-alt"}) == {"web"}
    kit.seen = {"web": {"why": "x", "old": False, "locked": False}}
    assert worker._our_services(kit.task, {}) == {"fetch", "web"}
    kit.docker.refuse = "ps"
    assert worker._our_services(kit.task, {}) is None


def test_a_service_the_release_broke_is_its_own(kit, monkeypatch):
    """It contains the change but runs from another repo, and is down now: still not somebody else's."""
    asked = []
    monkeypatch.setattr(affected, "look", lambda files, roots, images=None, down=False: asked.append(down) or {"web": {}})
    assert worker._our_services(kit.task, {}) == {"fetch", "web"} and asked == [True]

    def away(*a, **k):
        raise rw.Unreadable("docker ps")
    monkeypatch.setattr(affected, "look", away)
    assert worker._our_services(kit.task, {}) is None       # not known: then all are judged


def test_the_users_release_stays_as_it_was(kit):
    kit.agent, kit.result = lambda cwd: kit.docker.deploy(), section("fail")
    release(kit, by=None)
    assert "release" not in kit.done[0].ev and pipeline.AUTO_RELEASE_RULES not in kit.runs[0]
    assert "click on this release" in kit.runs[0] and kit.docker.c["fetch"]["Image"] == "sha256:new"


def test_without_a_way_back_no_agent_runs(kit):
    kit.docker.refuse = "ps"
    release(kit)
    assert not kit.runs and kit.failed[0].startswith(stage_result.NOTHING_YET)


def test_a_run_cut_off_by_the_usage_limit_is_looked_after(kit, monkeypatch):
    async def limited(task, **kw):
        kit.docker.deploy()
        return None, ""
    monkeypatch.setattr(worker, "_run_agent_session", limited)
    release(kit)
    assert kit.docker.c["fetch"]["Image"] == "sha256:old" and "Zurück auf dem alten Stand" in kit.notes[-1].text
