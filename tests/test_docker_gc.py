"""Docker cleanup after tasks: what goes, and every rule that keeps something."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from agent_team.worker import docker_gc as gc

NOW = 1_800_000_000.0
DAY = gc.DAY
P = "shop"


def iso(ts):
    return gc._iso(ts)


def ctr(cid, state="exited", image="sha256:img", task=None, project=P, stage="dev", **kw):
    labels = {gc.L_PROJECT: project} if project else {}
    if task is not None:
        labels.update({gc.L_TASK: str(task), gc.L_STAGE: stage})
    return gc.Container(cid, kw.get("name", cid), state, image, labels, kw.get("volumes", []),
                        kw.get("anon", []), kw.get("networks", []))


def img(iid, tags=(), size=1000, **labels):
    return gc.Image(iid, list(tags), size, {k.replace("_", "."): v for k, v in labels.items()})


def inv(containers=(), images=(), volumes=(), networks=()):
    return gc.Inventory(list(containers), list(images), list(volumes), list(networks))


def usage(since=NOW - 30 * DAY, **last):
    return {"since": iso(since), "last_run": iso(NOW),
            "images": {k: {"last": iso(v), "projects": [P]} for k, v in last.items()}}


def ids(plan, kind=None):
    return [a.id for a in plan.actions if kind is None or a.kind == kind]


# ---- task plan --------------------------------------------------------------

def test_only_stopped_containers_of_this_project_and_task():
    i = inv([ctr("a", task=7), ctr("b", task=7, state="running"), ctr("c", task=70),
             ctr("d", task=7, project="other"), ctr("e", task=None), ctr("f", task=7, state="created")])
    plan = gc.task_plan(i, P, 7, now=NOW)
    assert ids(plan) == ["a", "f"]
    assert plan.actions[0].cmds == [["docker", "rm", "-v", "a"]]          # anonymous volumes go with it
    assert any("läuft noch" in n for n in plan.notes)


def test_network_only_without_any_container():
    nets = [gc.Network("n1", "task-7-net", {gc.L_PROJECT: P, gc.L_TASK: "7"}, 0),
            gc.Network("n2", "task-7-db", {gc.L_PROJECT: P, gc.L_TASK: "7"}, 0),
            gc.Network("n3", "task-7-up", {gc.L_PROJECT: P, gc.L_TASK: "7"}, 1),
            gc.Network("n4", "plain", {gc.L_PROJECT: P}, 0)]
    i = inv([ctr("a", task=7, networks=["task-7-net"]),
             ctr("live", state="running", task=None, networks=["task-7-db"])],
            networks=nets)
    assert ids(gc.task_plan(i, P, 7, now=NOW), "network") == ["n1"]      # its container goes too


def test_test_image_goes_deploy_image_and_latest_stay():
    images = [img("sha256:t1", at_project=P, at_task="7", at_stage="dev"),
              img("sha256:t2", ["shop-x:latest"], at_project=P, at_task="7", at_stage="dev"),
              img("sha256:t3", at_project=P, at_task="7", at_stage="release-manager"),
              img("sha256:t4", at_project=P, at_task="7", at_stage="dev")]
    i = inv([ctr("a", task=7, image="sha256:t1"), ctr("x", state="running", image="sha256:t4")], images)
    plan = gc.task_plan(i, P, 7, confirm_roles={"release-manager"}, now=NOW)
    assert ids(plan, "image") == ["sha256:t1"]
    notes = " ".join(plan.notes)
    assert ":latest" in notes and "Deploy" in notes and "benutzt" in notes


def test_named_volume_is_only_reported():
    i = inv([ctr("a", task=7, volumes=["task-7-data"])],
            volumes=[gc.Volume("task-7-data", {gc.L_PROJECT: P, gc.L_TASK: "7"})])
    plan = gc.task_plan(i, P, 7, now=NOW)
    assert ids(plan) == ["a"] and any("nur gemeldet" in n for n in plan.notes)


# ---- images: 7 days after the last use --------------------------------------

def never_open(_):
    return False


def test_untagged_image_old_build_but_recent_use_stays():
    i = inv(images=[img("sha256:old", at_project=P)])
    assert ids(gc.image_plan(i, P, usage(**{"sha256:old": NOW - 2 * DAY}), gc.Protect(), never_open, now=NOW)) == []
    assert ids(gc.image_plan(i, P, usage(**{"sha256:old": NOW - 8 * DAY}), gc.Protect(), never_open,
                             now=NOW)) == ["sha256:old"]


def test_unknown_use_waits_for_a_full_collector_window():
    i = inv(images=[img("sha256:u", at_project=P)])
    assert ids(gc.image_plan(i, P, usage(since=NOW - 3 * DAY), gc.Protect(), never_open, now=NOW)) == []
    assert ids(gc.image_plan(i, P, {}, gc.Protect(), never_open, now=NOW)) == []
    assert ids(gc.image_plan(i, P, usage(since=NOW - 8 * DAY), gc.Protect(), never_open, now=NOW)) == ["sha256:u"]


def test_rollback_six_days_stays_eight_days_goes_without_any_tag():
    """No `docker tag` needed (the proxy refuses it): the register holds the id."""
    i = inv(images=[img("sha256:" + "a" * 64)])
    for age, expect in ((6, []), (8, ["sha256:" + "a" * 64])):
        prot = gc.Protect([{"image": "a" * 12, "project": P, "at": iso(NOW - age * DAY)}])
        got = gc.image_plan(i, P, usage(since=NOW - 30 * DAY), prot, never_open, now=NOW)
        assert ids(got) == expect, age


def test_id_only_in_deploy_notes_is_protected(tmp_path):
    d = tmp_path / "repo" / "docs" / "tasks" / "task-9"
    d.mkdir(parents=True)
    (d / "deploy_state_before.md").write_text("bot: image bbbbbbbbbbbb (vorher)\n")
    (d / "notes.md").write_text("cccccccccccc\n")
    docs = gc.doc_mentions([tmp_path / "repo"])
    assert "bbbbbbbbbbbb" in docs and "cccccccccccc" not in docs
    i = inv(images=[img("sha256:" + "b" * 64)], containers=[ctr("old", image="sha256:" + "b" * 64)])
    i.containers.clear()                      # attributed by the collector, not by a label
    u = usage(**{"sha256:" + "b" * 64: NOW - 20 * DAY})
    prot = gc.Protect([], {"bbbbbbbbbbbb": NOW - 1 * DAY})
    assert ids(gc.image_plan(i, P, u, prot, never_open, now=NOW)) == []
    prot.docs["bbbbbbbbbbbb"] = NOW - 9 * DAY
    assert ids(gc.image_plan(i, P, u, prot, never_open, now=NOW)) == ["sha256:" + "b" * 64]


def test_used_image_latest_and_unattributed_stay():
    images = [img("sha256:used", at_project=P), img("sha256:lat", ["x:latest"], at_project=P),
              img("sha256:stray"), img("sha256:tagged", ["shop:v1"], at_project=P)]
    i = inv([ctr("c", state="exited", image="sha256:used", task=None)], images)
    plan = gc.image_plan(i, P, usage(since=NOW - 30 * DAY), gc.Protect([{"image": "sha256:lat", "project": P,
                                                                       "at": iso(NOW - 30 * DAY)}]),
                         never_open, now=NOW)
    assert ids(plan) == []
    assert any("ohne Zuordnung" in n for n in plan.notes)


def test_image_of_an_open_task_stays():
    i = inv(images=[img("sha256:t", at_project=P, at_task="5")])
    assert ids(gc.image_plan(i, P, usage(), gc.Protect(), lambda t: t == 5, now=NOW)) == []


def test_unreadable_status_keeps_that_image():
    def unreadable(_):
        raise gc.Unreadable("kein Status")

    i = inv(images=[img("sha256:t", at_project=P, at_task="5"), img("sha256:u", at_project=P)])
    plan = gc.image_plan(i, P, usage(), gc.Protect(), unreadable, now=NOW)
    assert ids(plan) == ["sha256:u"] and any("kein Status" in n for n in plan.notes)


def test_rollback_tags_go_experiments_stay():
    """The register lists every image running before a deploy, experiments
    too: only the tag says what is a rollback state."""
    old = NOW - 20 * DAY
    images = [img("sha256:live", ["shop-app:latest"]), img("sha256:exp", ["shop-app:metabt-x"]),
              img("sha256:rb", ["shop-app:pre-task4"]), img("sha256:two", ["shop-app:vor-task-3", "shop-app:task-2"]),
              img("sha256:mix", ["shop-app:pre-task4", "shop-app:build9"]), img("sha256:t2", ["shop-app:task-2"]),
              img("sha256:open", ["shop-app:pre-task9"]), img("sha256:foreign", ["blog:pre-task4"])]
    reg = gc.Protect([{"image": i, "project": P, "at": iso(old)} for i in ("sha256:exp", "sha256:live")])
    i = inv([ctr("c", state="running", image="sha256:live")], images)
    got = gc.image_plan(i, P, usage(**{"sha256:live": NOW, "sha256:exp": old}), reg, lambda t: t == 9, now=NOW)
    assert ids(got) == ["sha256:rb", "sha256:two"]
    assert got.actions[1].cmds == [["docker", "rmi", "shop-app:vor-task-3"], ["docker", "rmi", "shop-app:task-2"]]


def test_young_rollback_image_the_collector_never_saw_stays():
    """A state built and replaced between two collector runs, or tagged by hand,
    has no use on record: it must not go the night after its deploy."""
    images = [img("sha256:young", ["shop-app:vor-kraeuter"]), img("sha256:old", ["shop-app:vor-raclette"]),
              img("sha256:live", ["shop-app:latest"])]
    images[0].created, images[1].created = NOW - DAY, NOW - 8 * DAY
    i = inv([ctr("c", state="running", image="sha256:live")], images)
    got = gc.image_plan(i, P, usage(**{"sha256:live": NOW}), gc.Protect(), lambda t: False, now=NOW)
    assert ids(got) == ["sha256:old"]


def test_task_image_with_its_own_name_or_from_a_chat_is_only_reported():
    images = [img("sha256:a", ["task-7-test:1"], at_project=P, at_task="7", at_stage="dev"),
              img("sha256:b", ["shop:experiment-7"], at_project=P, at_task="7", at_stage="dev"),
              img("sha256:c", at_project=P, at_task="7")]
    plan = gc.task_plan(inv(images=images), P, 7, now=NOW)
    assert ids(plan) == ["sha256:a"] and len(plan.notes) == 2


# ---- state files ------------------------------------------------------------

def test_collector_records_use_and_restarts_after_a_gap(tmp_path):
    path = tmp_path / "usage.json"
    d = gc.collect(path, [ctr("a", state="running", image="sha256:" + "x" * 8)], now=NOW)
    assert d["images"]["sha256:" + "x" * 8]["projects"] == [P] and d["since"] == iso(NOW)
    d = gc.collect(path, [], now=NOW + 3600)
    assert d["since"] == iso(NOW) and d["images"]["sha256:" + "x" * 8]["last"] == iso(NOW)
    d = gc.collect(path, [], now=NOW + 3600 + gc.GAP_S + 1)            # worker was down
    assert d["since"] == iso(NOW + 3600 + gc.GAP_S + 1)
    assert "sha256:" + "x" * 8 in d["images"]                                      # history kept


def test_broken_usage_or_register_is_unreadable(tmp_path):
    (tmp_path / "u.json").write_text("{broken")
    with pytest.raises(gc.Unreadable):
        gc.load_usage(tmp_path / "u.json")
    reg = tmp_path / "r.jsonl"
    gc.register(reg, "abc123abc123", P, "bot", 4, now=NOW)
    assert gc.load_register(reg)[0]["service"] == "bot"
    with reg.open("a") as f:
        f.write("not json\n")
    with pytest.raises(gc.Unreadable):
        gc.load_register(reg)
    assert gc.load_register(tmp_path / "missing.jsonl") == []
    d = gc.collect(tmp_path / "u.json", [], now=NOW)                       # collector starts over
    assert d["since"] == iso(NOW) and (tmp_path / "u.broken").exists()


def test_snapshot_registers_running_images_of_the_project(tmp_path):
    ps = [{"ID": "c1", "Names": "shop-app", "State": "running", "Image": "shop-app:latest",
           "Labels": f"{gc.L_PROJECT}={P},com.docker.compose.service=app,x=a,b"},
          {"ID": "c2", "Names": "other", "State": "running", "Image": "sha256:" + "o" * 64,
           "Labels": f"{gc.L_PROJECT}=other"},
          {"ID": "c3", "Names": "old", "State": "exited", "Image": "sha256:" + "e" * 64,
           "Labels": f"{gc.L_PROJECT}={P}"}]

    def run(cmd):
        if cmd[1] == "images":
            out = f"sha256:{'1' * 64} shop-app:latest\nsha256:{'2' * 64} <none>:<none>\n"
        else:
            out = "\n".join(json.dumps(c) for c in ps)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    cs = gc.containers(run)
    assert cs[0].labels["x"] == "a,b" and cs[0].image == "sha256:" + "1" * 64
    got = gc.snapshot(tmp_path / "r.jsonl", P, 12, "release", run)
    assert [(e["image"], e["service"], e["task"]) for e in got] == [("sha256:" + "1" * 64, "app", 12)]


def test_ps_image_resolution():
    refs = {"sha256:" + "1" * 64: "sha256:" + "1" * 64, "shop:latest": "sha256:" + "1" * 64}
    assert gc._resolve("shop", refs) == "sha256:" + "1" * 64
    assert gc._resolve("111111111111", refs) == "sha256:" + "1" * 64
    assert gc._resolve("gone:v1", refs) == "gone:v1"
    assert gc._resolve("shop:latest@sha256:" + "d" * 64, refs) == "sha256:" + "1" * 64


def test_unlabeled_objects_are_only_reported():
    i = inv([ctr("old", task=None), ctr("x", task=None, project="other")],
            networks=[gc.Network("n", "task-3-net", {gc.L_PROJECT: P}, 0)])
    notes = gc.unlabeled(i, P)
    assert len(notes) == 2 and "task-3-net" in notes[1]


def docker(containers, images):
    """``containers``: (name, image, labels), all ended; ``images``: id -> (tag, labels), without a tag as
    Docker 29 has it: not listed, but there when asked for."""
    def run(cmd):
        out = ""
        if cmd[1] == "images":
            out = "\n".join(f"{i} {tag or '<none>:<none>'}" for i, (tag, _) in images.items() if tag is not None)
        elif cmd[1] == "ps":
            out = "\n".join(json.dumps({"ID": n, "Names": n, "State": "exited", "Image": i, "CreatedAt": "2020-01-01 00:00:00 +0000 UTC",
                                        "Labels": ",".join(f"{k}={v}" for k, v in lb.items())}) for n, i, lb in containers)
        elif cmd[1:3] == ["image", "inspect"]:
            if not set(cmd[3:]) <= set(images):
                return subprocess.CompletedProcess(cmd, 1, "[]", "Error: No such image")
            out = json.dumps([{"Id": i, "RepoTags": [images[i][0]] if images[i][0] else [], "Config": {"Labels": images[i][1]}}
                              for i in cmd[3:]])
        return subprocess.CompletedProcess(cmd, 0, out, "")
    return run


STAGE = {gc.L_PROJECT: P, gc.L_TASK: "7", gc.L_STAGE: "dev"}
SERVICE = {"com.docker.compose.project": "shop", gc.L_COMPOSE: "False"}


@pytest.mark.parametrize("built_by", [STAGE, {gc.L_PROJECT: P, "at.image.task": "7", "at.image.stage": "dev"}])
def test_who_runs_a_tasks_image_is_not_the_task(built_by):
    """An image hands its labels down to whatever runs from it; older ones have those of the stage itself."""
    i = gc.inventory(docker(
        [("bench-76", "sha256:b", {**built_by, gc.L_CHAT: "research"}), ("shop-web", "sha256:b", {**built_by, **SERVICE}),
         ("by-hand", "sha256:b", built_by), ("task-70-x", "sha256:b", {**built_by, gc.L_TASK: "70"}),
         ("task-(", "sha256:b", {**built_by, gc.L_TASK: "("}),
         ("task-7-x", "sha256:b", {**built_by, **STAGE}), ("eager_hopper", "sha256:pg", STAGE)],
        {"sha256:b": ("shop-x:bench", built_by), "sha256:pg": ("postgres:16", {})}))
    plan = gc.task_plan(i, P, 7, now=NOW)
    assert ids(plan, "container") == ["task-7-x", "eager_hopper"]
    assert [n.split()[1] for n in gc.unlabeled(i, P)] == ["bench-76", "shop-web", "by-hand"]      # said, not removed
    assert gc.task_ids(i, P) == {7, 70}


def test_a_container_whose_image_lost_its_tag():
    """Built again since: docker no longer lists the image, but still has what it says."""
    scout = {gc.L_PROJECT: P, gc.L_SCOUT: "tests"}
    i = gc.inventory(docker(
        [("first-run", "sha256:old", STAGE), ("bench-76", "sha256:older", STAGE), ("by-digest", "redis@sha256:d", STAGE),
         ("scouts", "sha256:old", scout), ("not-the-scouts", "sha256:scouts", scout)],
        {"sha256:old": (None, {gc.L_PROJECT: P, "at.image.task": "7"}), "sha256:older": (None, STAGE), "redis@sha256:d": (None, {}),
         "sha256:scouts": (None, scout)}))
    assert ids(gc.task_plan(i, P, 7, now=NOW)) == ["first-run", "by-digest"]
    assert [c.name for c in i.containers if gc.L_SCOUT in c.labels] == ["scouts"]
    assert i.images == []                       # only looked at: what docker does not list is not up for removal


def test_a_container_whose_image_is_gone():
    """Nobody can tell what it has from there, only its name does."""
    i = gc.inventory(docker([("bench", "sha256:gone", STAGE), ("task-7-x", "sha256:gone", STAGE), ("task-70-x", "sha256:gone", STAGE)], {}))
    assert ids(gc.task_plan(i, P, 7, now=NOW)) == ["task-7-x"]


def test_a_committed_image_says_no_more_than_a_built_one():
    """It takes over the labels of its container, and those of that one's image: what they do not say is empty."""
    def by(**who):
        keys = ("task", "stage", "chat", "scout", "suite")
        return {gc.L_PROJECT: P, **{f"at.{k}": "" for k in keys}, **{f"at.image.{k}": who.get(k, "") for k in keys}}
    i = gc.inventory(docker(
        [("bench", "sha256:own", {**by(task="7", stage="dev"), **STAGE}), ("by-hand", "sha256:own", by(task="7", stage="dev")),
         ("scouts", "sha256:scouts", {**by(scout="tests"), gc.L_SCOUT: "tests"})],
        {"sha256:own": ("task-7-x:1", by(task="7", stage="dev")), "sha256:chat": ("task-9-x:1", by(chat="research")),
         "sha256:scouts": ("x:1", by(scout="tests"))}))
    assert ids(gc.task_plan(i, P, 7, now=NOW)) == ["bench"] and gc.task_ids(i, P) == {7}
    assert [n.split()[1] for n in gc.unlabeled(i, P)] == ["by-hand", "scouts"]
    i.containers = [c for c in i.containers if c.name == "scouts"]
    assert ids(gc.scout_plan(i, P, now=NOW)) == ["scouts"] and ids(gc.task_plan(i, P, 7, now=NOW)) == ["sha256:own"]


def test_an_image_still_belongs_to_the_task_that_built_it():
    def by(stage, **more):
        return {gc.L_PROJECT: P, "at.image.task": "7", "at.image.stage": stage, **more}
    i = gc.inventory(docker([], {
        "sha256:t": ("task-7-x:1", by("dev")), "sha256:child": ("", {**by("dev"), gc.L_TASK: "9", gc.L_STAGE: "ops"}),
        "sha256:ops": ("", by("ops")), "sha256:other": ("", by("dev", **{"at.image.task": "8"}))}))
    plan = gc.task_plan(i, P, 7, confirm_roles={"ops"}, now=NOW)
    assert sorted(ids(plan)) == ["sha256:child", "sha256:t"] and "beim Deploy gebaut" in " ".join(plan.notes)
    assert gc.task_ids(i, P) == {7, 8}


def test_inventory_failure_is_unreadable():
    def run(cmd):
        return subprocess.CompletedProcess(cmd, 1, "", "agent-docker-proxy: denied")

    with pytest.raises(gc.Unreadable):
        gc.inventory(run)


# ---- execution and log ------------------------------------------------------

def test_dry_run_runs_nothing_and_logs(tmp_path):
    calls = []
    plan = gc.Plan([gc.Action("container", "abc", "task-7-x", 7, "beendet", [["docker", "rm", "-v", "abc"]])],
                   ["Volume v — nur gemeldet"])
    log = gc.GcLog(tmp_path / "gc.log")
    done = gc.execute(plan, "dry-run", log, lambda c: calls.append(c))
    assert calls == [] and len(done) == 1
    lines = (tmp_path / "gc.log").read_text().splitlines()
    assert all(len(ln.split(" | ")) >= 3 for ln in lines)
    assert lines[-1].split(" | ")[1] == "DRY" and "task-7-x" in lines[-1]


def test_refusal_is_logged_and_the_rest_continues(tmp_path):
    plan = gc.Plan([gc.Action("image", "i1", "x", 1, "r", [["docker", "rmi", "i1"]]),
                    gc.Action("image", "i2", "y", 1, "r", [["docker", "rmi", "i2"]])])

    def run(cmd):
        return subprocess.CompletedProcess(cmd, 1 if cmd[-1] == "i1" else 0, "", "agent-docker-proxy: no")

    done = gc.execute(plan, "on", gc.GcLog(tmp_path / "gc.log"), run)
    assert [a.id for a in done] == ["i2"]
    assert "| WARN |" in (tmp_path / "gc.log").read_text()


def test_config_switches(monkeypatch):
    monkeypatch.delenv("AT_DOCKER_GC", raising=False)
    monkeypatch.delenv("AT_DOCKER_GC_IMAGES", raising=False)

    def modes(**cfg):
        c = gc.config({"docker_gc": cfg})
        return c.mode, c.images

    assert modes() == ("on", "dry-run")
    assert modes(images="on", keep_days=10) == ("on", "on")
    assert modes(mode="dry-run", images="on") == ("dry-run", "dry-run")   # never further than mode
    assert modes(mode=False, images=True) == ("off", "off")               # YAML: bare off / on
    assert modes(mode="bogus") == ("dry-run", "dry-run")
    monkeypatch.setenv("AT_DOCKER_GC_IMAGES", "on")
    assert modes() == ("on", "on")
    monkeypatch.setenv("AT_DOCKER_GC", "off")
    assert modes() == ("off", "off")


def test_disk_warning_from_threshold(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, "disk_pct", lambda p: 81.0)
    run = lambda c: subprocess.CompletedProcess(c, 0, "TYPE TOTAL\nImages 3", "")  # noqa: E731
    title, body = gc.disk_warning(tmp_path, 80, [], run)
    assert "81" in title and "Images 3" in body
    monkeypatch.setattr(gc, "disk_pct", lambda p: 79.0)
    assert gc.disk_warning(tmp_path, 80, [], run) is None


def test_leftover_task_folder_is_reported_with_recent_flag(tmp_path):
    (tmp_path / "5" / "logs").mkdir(parents=True)
    (tmp_path / "5" / "logs" / "run.log").write_text("x" * 2048)
    (tmp_path / "6").mkdir()
    notes = gc.leftover_folders(tmp_path, {6})
    assert len(notes) == 1 and "48 h" in notes[0] and "2.0 KB" in notes[0]


def test_label_env_and_cli_register(tmp_path, monkeypatch):
    env = gc.label_env("my shop", 12, "dev")
    assert env[gc.LABELS_ENV] == "at.project=my-shop,at.task=12,at.stage=dev"
    monkeypatch.setenv(gc.LABELS_ENV, env[gc.LABELS_ENV])
    monkeypatch.setenv("TASKS_CONTROL_DIR", str(tmp_path))
    assert gc.main(["register", "--image", "abcdefabcdef", "--service", "bot"]) == 0
    e = gc.load_register(tmp_path / "docker-gc" / "rollback.jsonl")[0]
    assert (e["project"], e["task"], e["service"]) == ("my-shop", 12, "bot")


# ---- the docker wrapper -----------------------------------------------------

WRAPPER = Path(__file__).resolve().parents[1] / "tools" / "docker-labels"


def wrapper():
    loader = importlib.machinery.SourceFileLoader("docker_labels", str(WRAPPER))
    spec = importlib.util.spec_from_loader("docker_labels", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


SPEC = "at.project=shop,at.task=7,at.stage=dev"
L = ["--label", "at.project=shop", "--label", "at.task=7", "--label", "at.stage=dev"]
BUILT = ["--label", "at.project=shop", "--label", "at.image.task=7", "--label", "at.image.stage=dev"]
COMMITTED = ["--change", 'LABEL at.task="" at.stage="" at.chat="" at.scout="" at.suite="" at.image.task="7" at.image.stage="dev"'
             ' at.image.chat="" at.image.scout="" at.image.suite="" at.project="shop"']


@pytest.mark.parametrize("args,expect", [
    (["run", "--rm", "img"], ["run", *L, "--rm", "img"]),
    (["--context", "x", "run", "img"], ["--context", "x", "run", *L, "img"]),
    (["-H", "unix:///s", "create", "img"], ["-H", "unix:///s", "create", *L, "img"]),
    (["container", "run", "img"], ["container", "run", *L, "img"]),
    (["build", "-t", "t", "."], ["build", *BUILT, "-t", "t", "."]),
    (["buildx", "build", "."], ["buildx", "build", *BUILT, "."]),
    (["image", "build", "."], ["image", "build", *BUILT, "."]),
    (["commit", "-a", "me", "c", "x:1"], ["commit", *COMMITTED, "-a", "me", "c", "x:1"]),
    (["container", "commit", "c"], ["container", "commit", *COMMITTED, "c"]),
    (["volume", "create", "v"], ["volume", "create", *L, "v"]),
    (["network", "create", "n"], ["network", "create", *L, "n"]),
    (["ps", "-a"], ["ps", "-a"]),
    (["compose", "run", "x"], ["compose", "run", "x"]),
    (["exec", "c", "run"], ["exec", "c", "run"]),
    (["network", "rm", "n"], ["network", "rm", "n"]),
])
def test_wrapper_adds_labels_only_where_something_is_created(args, expect):
    assert wrapper().rewrite(args, SPEC) == expect


def test_wrapper_passes_through_without_labels():
    assert wrapper().rewrite(["run", "img"], "") == ["run", "img"]


def test_wrapper_execs_the_real_docker(tmp_path):
    fake = tmp_path / "docker"
    fake.write_text("#!/bin/sh\necho \"$@\"\n")
    fake.chmod(0o755)
    env = {**os.environ, "AT_DOCKER_REAL": str(fake), "AT_DOCKER_LABELS": SPEC}
    out = subprocess.run(["python3", "-IS", str(WRAPPER), "run", "img"], env=env,
                         capture_output=True, text=True, timeout=30).stdout.strip()
    assert out == "run " + " ".join(L) + " img"


def test_chat_label_env_plain():
    assert gc.chat_label_env("demo", "demo-research", None) == {
        "AT_DOCKER_LABELS": "at.project=demo,at.chat=demo-research"}


def test_chat_label_env_task_chat():
    assert gc.chat_label_env("demo", "demo-task-12", 12) == {
        "AT_DOCKER_LABELS": "at.project=demo,at.chat=demo-task-12,at.task=12"}


def test_chat_label_env_cleans():
    spec = gc.chat_label_env("demo", "a,at.task=9=b", None)["AT_DOCKER_LABELS"]
    assert spec == "at.project=demo,at.chat=a-at.task-9-b"
    assert len(spec.split(",")) == 2


def test_wrapper_adds_chat_label():
    spec = gc.chat_label_env("demo", "demo-research", None)["AT_DOCKER_LABELS"]
    out = wrapper().rewrite(["run", "x"], spec)
    assert out == ["run", "--label", "at.project=demo", "--label", "at.chat=demo-research", "x"]


# ---- what still runs: a stage's test database, a scout's leftovers -----------

PG = gc.Image("sha256:pg", ["postgres:16-alpine"], 1, {})


def aged(c, days=2.0):
    c.created = NOW - days * DAY
    return c


def test_a_forgotten_test_database_goes_other_running_containers_stay():
    def run(cid, days=2.0, image="sha256:pg", **kw):
        return aged(ctr(cid, state="running", image=image, task=7, **kw), days)
    compose, chat, unknown_age = run("compose"), run("chat"), run("age")
    compose.labels[gc.L_COMPOSE] = "shop"
    del chat.labels[gc.L_STAGE]
    unknown_age.created = None
    i = inv([run("pg"), run("fresh", 0.5), run("backtest", image="sha256:img"), run("live", stage="ops"),
             run("other", project="x"), compose, chat, unknown_age], images=[PG])
    plan = gc.task_plan(i, P, 7, confirm_roles={"ops"}, now=NOW)
    assert ids(plan) == ["pg"] and plan.actions[0].cmds == [["docker", "rm", "-f", "-v", "pg"]]


def test_scout_leftovers_go_after_a_day():
    def scout(cid, days=2.0, state="running", **labels):
        c = aged(ctr(cid, state=state, networks=["scout-net"] if cid == "old" else []), days)
        c.labels.update({gc.L_SCOUT: "tests", **labels})
        return c
    nets = [gc.Network("n1", "scout-net", {gc.L_PROJECT: P, gc.L_SCOUT: "tests"}, 1, NOW - 2 * DAY),
            gc.Network("n3", "just-made", {gc.L_PROJECT: P, gc.L_SCOUT: "tests"}, 0, NOW - 60),
            gc.Network("n2", "net-2", {gc.L_PROJECT: P}, 0)]
    foreign = scout("foreign")
    foreign.labels[gc.L_PROJECT] = "x"
    i = inv([scout("old"), scout("done", state="exited"), scout("fresh", 0.2), foreign, aged(ctr("plain")),
             scout("svc", **{gc.L_COMPOSE: "shop"}),
             # run by a chat / a stage on an image a scout built: the label is only inherited
             scout("chat-run", **{gc.L_CHAT: "lead"}), scout("stage-run", **{gc.L_STAGE: "ops", gc.L_TASK: "7"}),
             # a scout's plain run on a Compose-built image
             scout("inherited", **{"com.docker.compose.project": "shop"})], networks=nets)
    assert ids(gc.scout_plan(i, P, now=NOW)) == ["old", "done", "inherited", "n1"]
    assert gc.scout_label_env(P, "tests") == {gc.LABELS_ENV: "at.project=shop,at.scout=tests"}


def test_docker_ps_time():
    assert gc._created("2027-01-15 08:00:00 +0000 UTC") == NOW and gc._created("") is None
    assert gc._created(gc._ISO_RE.sub(r"\1 \2 ", "2027-01-15T08:00:00.123456789Z")) == NOW
    assert gc._created(gc._ISO_RE.sub(r"\1 \2 ", "2027-01-15T09:00:00.1+01:00")) == NOW


@pytest.mark.parametrize("who", ["at.scout=tests", "at.chat=shop-lead", "at.suite=1"])
def test_an_image_does_not_say_who_starts_it(who):
    spec = f"at.project=shop,{who}"
    assert who in wrapper().rewrite(["run", "x"], spec)
    built = wrapper().rewrite(["build", "."], spec)
    assert "at.project=shop" in built and who not in built and who.replace("at.", "at.image.") in built
