"""Services that contain a change and those a release left on the old code."""

from __future__ import annotations

import json
import subprocess

import pytest

from agent_team.worker import affected, release_watch
from agent_team.worker.docker_gc import L_CHAT, L_PROJECT, Unreadable

from docker_kit import ps

ROOT, OLD, NEW, LIVE = "/srv/demo", "2026-03-01T08:00:00Z", "2026-03-01T10:30:00.123456789Z", "2026-03-01T10:00:00+01:00"
LB = "com.docker.compose."


class Docker:
    """What `docker` says about the services of ``ROOT``."""

    def __init__(self):
        self.c, self.images, self.cfg, self.calls = {}, {"sha256:db": OLD}, {}, []
        for name, repo in (("fetch", "data"), ("scrape", "data"), ("web", "app"), ("demo-live-x", "bots")):
            self.up(name, repo)
            self.cfg.setdefault(repo, {})[name] = {"build": {"context": f"{ROOT}/{repo}"}, "environment": {"KEY": "${KEY}"}}
        self.up("db", "infra", image="sha256:db", binds=["/srv/by/way/of/srv/demo/infra/sql/health.sql", "/mnt/disk/pg"])
        self.c["db"]["Mounts"].append({"Type": "bind", "Source": f"{ROOT}/infra/sql/init.sql", "Destination": "/docker-entrypoint-initdb.d/a.sql"})
        self.cfg["infra"] = {"db": {"image": "postgres:16"}}

    def up(self, name, repo=None, image=None, created=OLD, started=OLD, binds=(), own=None, status="running"):
        """``own``: the labels of one that compose does not know."""
        image = image or f"sha256:{name}"
        self.images.setdefault(image, OLD)
        labels = {LB + "project": repo, LB + "service": name}
        if own is not None:
            labels |= own
        else:
            labels |= {LB + "project.working_dir": f"{ROOT}/{repo}", LB + "project.config_files": f"{ROOT}/{repo}/docker-compose.yml"}
        self.c[name] = {"Id": f"id-{name}", "Name": "/" + name, "Image": image, "Created": created, "RestartCount": 0,
                        "State": {"Status": status, "StartedAt": started}, "Config": {"Image": f"{name}:latest", "Labels": labels},
                        "Mounts": [{"Type": "bind", "Source": b} for b in binds]}

    def build(self, name, image=None, made=NEW):
        c = self.c[name]
        image = image or f"sha256:{name}-new"
        self.images[image] = made
        self.up(name, c["Config"]["Labels"][LB + "project"], image=image, created=NEW, started=NEW)

    def __call__(self, cmd):
        self.calls.append(cmd)
        out = ""
        if cmd[1] == "ps":
            out = ps(cmd, [(c["Id"], c["Name"][1:], c["Config"]["Labels"], c["State"]["Status"]) for c in self.c.values()])
        elif cmd[1:3] == ["container", "inspect"]:
            out = json.dumps([c for c in self.c.values() if c["Id"] in cmd or c["Name"][1:] in cmd])
        elif cmd[1:3] == ["image", "inspect"]:
            out = json.dumps([{"Id": i, "Created": t} for i, t in self.images.items() if i in cmd])
        elif cmd[1] == "compose":
            cfg = self.cfg.get(cmd[cmd.index("-p") + 1])
            if cfg is None:
                return subprocess.CompletedProcess(cmd, 1, "", "invalid")
            out = json.dumps({"services": cfg})
        return subprocess.CompletedProcess(cmd, 0, out, "")


@pytest.fixture()
def d():
    return Docker()


def look(d, *files, images=None):
    return affected.look({f: LIVE for f in files}, [ROOT, ""], images, d)


def old(seen):
    return sorted(n for n, s in seen.items() if s["old"])


def test_every_service_built_from_the_folder_counts(d):
    assert old(look(d, "data/fetchers/x.py")) == ["fetch", "scrape"]
    d.build("fetch")
    seen = look(d, "data/fetchers/x.py")
    assert old(seen) == ["scrape"] and seen["scrape"]["why"] == "built from data" and not seen["fetch"]["old"]
    assert look(d, "elsewhere/x.py") == {} and look(d, "data-old/x.py") == {}
    assert all("--no-interpolate" in c and "--no-env-resolution" in c for c in d.calls if c[1] == "compose")


def test_a_cached_build_is_new_when_the_image_is_another_one(d):
    d.build("fetch", made=OLD)
    assert old(look(d, "data/x.py")) == ["fetch", "scrape"]
    assert old(look(d, "data/x.py", images={"fetch": "sha256:fetch"})) == ["scrape"]


def test_a_mounted_file_needs_a_restart_only(d):
    seen = look(d, "infra/sql/health.sql")
    assert old(seen) == ["db"] and "mounted" in seen["db"]["why"]
    d.c["db"]["State"]["StartedAt"] = NEW
    assert old(look(d, "infra/sql/health.sql")) == []
    assert look(d, "infra/sql/other.sql") == {} and look(d, "infra/sql/init.sql") == {}     # an init script is read once


def test_settings_are_no_code(d):
    assert look(d, "data/docker-compose.yml", "data/.env.example", "app/.gitignore", "data/compose.test.yaml") == {}
    d.c["fetch"]["Config"]["Labels"][LB + "project.config_files"] = f"{ROOT}/data/run.yml"
    assert look(d, "data/run.yml") == {} and old(look(d, "data/run.yml", "data/x.py")) == ["fetch", "scrape"]


def test_an_unreadable_compose_file_means_the_whole_folder(d):
    del d.cfg["data"]
    assert old(look(d, "data/x.py")) == ["fetch", "scrape"]


def test_what_does_not_run_is_left_out(d):
    d.up("scrape", "data", status="exited")
    assert old(look(d, "data/x.py")) == ["fetch"]
    assert set(affected.look({"data/x.py": LIVE}, [ROOT], None, d, down=True)) == {"fetch", "scrape"}


def test_a_service_on_an_image_that_another_one_builds(d):
    """A collector that only says ``image:`` kept its old code while the service that builds the image got the new."""
    d.cfg["data"]["fetch"]["image"] = "data:latest"
    d.cfg["data"]["gauge"], d.cfg["app"]["helper"], d.cfg["app"]["other"] = {"image": "data:latest"}, {"image": "data"}, {"image": "data-scrape"}
    for name, repo, ref in (("gauge", "data", "data:latest"), ("helper", "app", "data"), ("other", "app", "data-scrape"), ("db2", "app", "postgres:16")):
        d.up(name, repo, image="sha256:fetch")
        d.c[name]["Config"]["Image"] = ref
    d.cfg["app"]["db2"] = {"image": "postgres:16"}
    assert old(look(d, "data/x.py")) == ["fetch", "gauge", "helper", "other", "scrape"]
    d.build("fetch")
    seen = look(d, "data/x.py")
    assert old(seen) == ["gauge", "helper", "other", "scrape"] and seen["gauge"]["why"] == "built from data"
    assert old(look(d, "app/x.py")) == ["web"]


def test_a_service_its_compose_file_no_longer_knows(d):
    del d.cfg["data"]["scrape"]
    assert old(look(d, "data/x.py")) == ["fetch", "scrape"]


def test_containers_a_service_starts_itself(d, monkeypatch):
    monkeypatch.setattr(release_watch, "OWN", "demo")
    ours = {L_PROJECT: "demo", LB + "oneoff": "True"}
    for n in ("bot-01", "bot-02", "bot-13"):
        d.up(n, "data", image="sha256:fetch", own=ours)
    d.up("task-7-suite", "data", image="sha256:fetch", own=ours)
    d.up("eval-1", "data", image="sha256:fetch", own={L_PROJECT: "demo", L_CHAT: "research"})
    d.up("calc-1", "data", image="sha256:fetch", own={})      # by hand, from an image of ours
    d.c["scrape"]["Config"]["Labels"] |= {L_PROJECT: "demo", LB + "oneoff": "False"}       # started anew by a release stage
    d.up("job-1", "app", image="sha256:web", own=ours)
    seen = look(d, "data/x.py")
    assert seen["bot-*"]["old"] and seen["bot-*"]["why"].startswith("3 containers")
    d.build("fetch")
    for n in ("bot-01", "bot-02"):
        d.up(n, "data", image="sha256:fetch-new", own=ours)
    assert "1 of them from an older image" in look(d, "data/x.py")["bot-*"]["why"]
    d.up("bot-13", "data", image="sha256:fetch-new", own=ours)
    assert not look(d, "data/x.py")["bot-*"]["old"]


def test_what_is_left(d, monkeypatch):
    monkeypatch.setenv("AT_LOCKED_SERVICES", "demo-live-* (real money; not demo-live-data-*)")
    assert affected.locked("demo-live-x") and not affected.locked("demo-live-data-y") and not affected.locked("fetch")
    seen = look(d, "data/x.py", "bots/b.py", "app/w.py")
    assert affected.left(seen, {"scr*": "liest die Datei nicht", "web": ""}) == {
        "old": {"fetch": "built from data", "web": "built from app"}, "said": {"scrape": "liest die Datei nicht"}, "locked": ["demo-live-x"]}
    assert "- `demo-live-x`: built from bots (locked" in affected.rows(seen)
    monkeypatch.delenv("AT_LOCKED_SERVICES")
    assert not affected.locked("demo-live-x")


def test_docker_away_is_said(d):
    with pytest.raises(Unreadable):
        affected.look({"data/x.py": LIVE}, [ROOT], None, lambda cmd: subprocess.CompletedProcess(cmd, 1, "", "refused"))


def git(cwd, *args, at="2026-03-01T09:00:00+0000"):
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(cwd), "GIT_COMMITTER_DATE": at, "GIT_AUTHOR_DATE": at,
           **{f"GIT_{w}_{k}": "t@example.org" for w in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")}}
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env).stdout


def test_everything_that_came_in_since_the_last_build(d, tmp_path):
    """The bots run on an image from 08:00; by then only the first commit was in the live folder."""
    bots = tmp_path / "bots"
    (bots / "src").mkdir(parents=True)

    def commit(subject, at, name="src/a.py"):
        (bots / name).write_text(subject)
        git(bots, "add", "-A", at=at)
        git(bots, "commit", "-qm", subject, at=at)
    git(bots, "init", "-q", "-b", "main")
    commit("Task #1 Stufe 1", "2026-03-01T07:00:00+0000")
    commit("Task #2 Stufe 1", "2026-03-01T09:00:00+0000")
    commit("Kleineres Image", "2026-03-01T09:10:00+0000", "Dockerfile")
    d.up("demo-live-y", "bots", image="sha256:other", binds=[f"{ROOT}/bots/src"])
    d.cfg["bots"]["demo-live-y"] = {"image": "python:3"}

    def run(cmd):
        return subprocess.run(cmd, capture_output=True, text=True) if cmd[0] == "git" else d(cmd)
    got = affected.along(["demo-live-x"], [ROOT], str(tmp_path), run)
    assert [(c["repo"], c["subject"]) for c in got["commits"]] == [("bots", "Kleineres Image"), ("bots", "Task #2 Stufe 1")]
    assert got["since"] == "2026-03-01T08:00:00+00:00" and got["unknown"] == []
    # What came in after the user was asked, whatever the containers look like by then.
    asked = got["heads"]
    assert set(asked) == {"bots", "bots/docker-compose.yml"} and affected.came(asked, str(tmp_path), run) == []
    commit("Task #3 Stufe 1", "2026-03-01T11:00:00+0000")
    assert [c["subject"] for c in affected.came(asked, str(tmp_path), run)] == ["Task #3 Stufe 1"]
    git(bots, "reset", "-q", "--hard", "HEAD~2")
    assert [c["subject"] for c in affected.came(asked, str(tmp_path), run)] == [affected.TAKEN_BACK]
    git(bots, "reset", "-q", "--hard", "HEAD@{1}")
    git(bots, "reset", "-q", "--hard", "HEAD~1")
    # Not built, but it reads the folder; and the compose file it is started from.
    assert [c["subject"] for c in affected.along(["demo-live-y"], [ROOT], str(tmp_path), run)["commits"]] == ["Task #2 Stufe 1"]
    # Older than the reflog, or no such container: said, not guessed.
    d.images["sha256:demo-live-x"] = "2026-02-01T08:00:00Z"
    got = affected.along(["demo-live-x", "demo-live-z", "demo-live-y"], [ROOT], str(tmp_path), run)
    assert got["unknown"] == ["demo-live-x", "demo-live-z"] and [c["subject"] for c in got["commits"]] == ["Task #2 Stufe 1"]
    assert "bots" in got["heads"]       # what comes in from now on is noticed all the same
    d.build("demo-live-x")
    assert affected.along(["demo-live-x"], [ROOT], str(tmp_path), run)["commits"] == []
    # An image that another service builds; and a service that is no longer in the compose file.
    d.cfg["bots"]["demo-live-x"]["image"] = "bots:1"
    d.cfg["bots"]["demo-live-y"] = {"image": "bots:1"}
    d.c["demo-live-y"]["Config"]["Image"] = "bots:1"
    assert len(affected.along(["demo-live-y"], [ROOT], str(tmp_path), run)["commits"]) == 2
    d.cfg["bots"].pop("demo-live-x")
    d.cfg["bots"]["demo-live-y"] = {"image": "python:3"}
    assert affected.along(["demo-live-x"], [ROOT], str(tmp_path), run)["unknown"] == ["demo-live-x"]
