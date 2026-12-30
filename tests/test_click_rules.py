"""What a change contains that only the user lets through: the project's own
rules, new internet addresses, and the adviser's stage in front of the click."""

from __future__ import annotations

import dataclasses
import json

import pytest

from agent_team import projects
from agent_team.tasks import agent_roles, autorelease, click_rules, db, hosts, mirror, red_lines
from test_autoclose import env, sql, state  # noqa: F401
from test_autorelease import OK, REPO, diff, on, ready, why  # noqa: F401
from test_autostart import plan

RULES = r"""
demo:
  advisor: legal
  rules:
    - {line: legal, what: Impressum, files: 'web/imprint\.html$'}
    - {line: legal, what: Hinweis fehlt, files: 'web/.*\.html$', removed: 'no guarantee'}
    - {line: source, what: neue Quelle, new_files: 'src/sources/[^/]+\.py$'}
    - {line: source, what: Quelle eingeschaltet, files: 'sources\.yml$', added: '^\s*enabled:\s*true'}
    - {line: source, what: öftere Abrufe, files: 'sources\.yml$', smaller: 'interval', larger: 'max_\w+'}
    - {line: source, what: Verbotsliste, files: 'tests/test_banned\.py$'}
    - {line: privacy, what: Speicher im Browser, added: 'localStorage\.setItem'}
"""


@pytest.fixture()
def rules(tmp_path, monkeypatch):
    def write(text=RULES):
        (tmp_path / "click-rules.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(projects, "CONFIG_FILE", tmp_path / "projects.yaml")
    write()
    return write


def patch(path, *lines, new=False):
    return (f"diff --git a/{path} b/{path}\n" + ("new file mode 100644\n--- /dev/null\n" if new else f"--- a/{path}\n")
            + f"+++ b/{path}\n@@ -1 +1 @@\n" + "\n".join(lines) + "\n")


@pytest.mark.parametrize("line,found", [
    ('URL = "https://www.shop.de/offers"', {"shop.de"}),
    (r'RX = re.compile(r"(?:www\.)?media\.shop\.de/x")', {"media.shop.de"}),
    ("cdx: archive.shop.org/cdx", {"archive.shop.org"}),
    ('<script src="https://cdn.shop.io/x.js">', {"cdn.shop.io"}),
    ("host = 'api.shop.app'", {"api.shop.app"}),
    ('get("http://8.8.8.8/x")', {"8.8.8.8"}),
    ('get("http://192.168.1.4/x")', set()), ('get("http://demo-db:5432")', set()),
    ("L.tiles('https://{s}.tile.shop.org/{z}.png')", {"tile.shop.org"}), ('f"https://{LAND}.shop.com/x"', {"shop.com"}),
    ('<script src="//cdn.shop.de/x.js">', {"cdn.shop.de"}), ("u = BASE + '.shop.de/x'", {"shop.de"}), ('f"https://{HOST}/x"', set()),
    ("open('a/credentials.json')", set()), ('f"{x}.csv"', set()),
    ("a = 1  # see https://shop.de", set()), ("// see shop.de", set()), ("{# https://shop.de #}", set()),
    ('db.info("x"); self.app.state = 1', set()), ("mail@shop.de", set()), ('xmlns="http://www.w3.org/2000/svg"', set())])
def test_hosts_named_in_a_line(line, found):
    assert hosts.named(line) == found


@pytest.mark.parametrize("change,hit", [
    (patch("web/imprint.html", "+x"), "Impressum"),
    (patch("web/list.html", "-Prices without: no guarantee", "+Prices"), "Hinweis fehlt"),
    (patch("web/list.html", "-Prices, no guarantee", "+All prices, no guarantee"), ""),
    (patch("src/sources/shop.py", "+a = 1", new=True), "neue Quelle"),
    (patch("src/sources/shop.py", "-a = 1", "+a = 2"), ""),
    (patch("config/sources.yml", "-    enabled: false", "+    enabled: true"), "Quelle eingeschaltet"),
    (patch("config/sources.yml", "+    # enabled: true"), ""),
    (patch("config/sources.yml", "-  interval_hours: 24", "+  interval_hours: 0.5"), "öftere Abrufe"),
    (patch("config/sources.yml", "-  interval_hours: 12", "+  interval_hours: 24"), ""),
    (patch("config/sources.yml", "-  max_pages: 8", "+  max_pages: 80"), "öftere Abrufe"),
    (patch("config/sources.yml", "-  max_pages: 80", "+  max_pages: 8"), ""),
    (patch("config/sources.yml", "-  max_pages: 80"), "öftere Abrufe"), (patch("config/sources.yml", "+  max_pages: 900"), "öftere Abrufe"),
    (patch("config/sources.yml", "-  x: Http(a, interval=2.0)", "+  x: Http(a)"), "öftere Abrufe"),
    (patch("config/sources.yml", "+  interval_hours: 24"), ""),
    (patch("tests/test_banned.py", "-assert banned", "+pass"), "Verbotsliste"),
    (patch("web/app.js", "+localStorage.setItem('seen', 1)"), "Speicher im Browser"),
    (patch("tests/app.js", "+localStorage.setItem('seen', 1)"), ""),
    (patch("web/a.js", "-  localStorage.setItem('a-long-key', value)") + patch("web/b.js", "+localStorage.setItem('a-long-key', value)"), ""),
    (patch("web/a.html", "-<p>Prices are given with no guarantee</p>") + patch("web/z.html", "+<p>Prices are given with no guarantee</p>"), "Hinweis fehlt")])
def test_a_rule_sees_what_changed(on, rules, change, hit):  # noqa: F811
    tid = ready()
    diff(tid, change)
    assert why(tid) == (f"enthält: {hit} ({change.split(' b/')[1].splitlines()[0]})" if hit else "")
    assert (autorelease.tick() is None) == bool(hit)


def test_a_new_address_needs_no_rule(on, rules):  # noqa: F811
    rules("demo: {rules: []}")
    tid = ready(repos={REPO: {"ahead": 1, "unsaved": False, "new_hosts": [["shop.de", "src/a.py"]]}})
    assert why(tid) == "enthält: neue Internet-Adresse shop.de (src/a.py)"


def test_what_cannot_be_checked_stays_the_users(on, rules):  # noqa: F811
    tid = ready(repos={REPO: {"ahead": 1, "unsaved": False}})
    assert "nicht geprüft" in why(tid)      # the worker did not look for addresses
    tid = ready("Suche leer")
    assert why(tid) == ""
    for broken in ("demo: [", "demo: {rule: []}", "demo: {rules: [{line: legal, what: x}]}", "demo: {rules: [{line: fun, what: x, files: y}]}",
                   "demo: {rules: [{line: legal, what: x, files: '('}]}", "demo: {rules: [{line: legal, what: x, files: 3}]}", "- a",
                   "", "dmeo: {rules: []}"):        # a lost entry is not "nothing to ask"
        rules(broken)
        assert "nicht geprüft" in why(tid), broken
        assert click_rules.advisor() == "" and click_rules.in_task(tid) is None
    rules("demo: {rules: []}\nother: {rules: [{line: legal, what: x, files: '.'}]}")
    assert why(tid) == ""
    (projects.CONFIG_FILE.with_name("click-rules.yaml")).unlink()
    assert "nicht geprüft" in why(tid)
    with projects.use(dataclasses.replace(projects.current(), autopilot_release=False)):
        assert click_rules.in_task(tid) == {}       # no release by itself: the file may be missing


def test_the_advisers_part_in_a_task_leaves_the_release_to_the_user(on, rules):  # noqa: F811
    tid = ready()
    sql("UPDATE task_stages SET role='legal' WHERE task_id=? AND seq=1", tid)
    assert "war beteiligt" in why(tid)
    rules("demo: {rules: []}")
    assert why(tid) == ""


# ---- while the task is under way ---------------------------------------------

@pytest.fixture()
def team(on, monkeypatch):  # noqa: F811
    """The demo team with an adviser."""
    roles = agent_roles.current()
    kind = next(r for r in roles.ROLE_BY_ID.values() if r.kind == agent_roles.KIND_ADVISE and r.is_stage)
    more = dataclasses.replace(roles, ROLES=(*(r for r in roles.ROLES if r.id != "legal"), dataclasses.replace(kind, id="legal", label="Jurist")))
    monkeypatch.setattr(agent_roles, "current", lambda: more)
    return on


def started(own=1, level="full-bots"):
    tid = db.create_task("Export repariert", "d", 2, [REPO])["id"]
    sql("UPDATE tasks SET status='planning', mode='pipeline', self_started=?, autopilot=? WHERE id=?", own, level, tid)
    return tid


WORK = [{"role": "implementation-engineer", "goal": "g"}, {"role": "reviewer", "goal": "h"}, {"role": "integration-ops", "goal": "i"}]


def roles_of(tid):
    return [(s["seq"], s["role"], s["status"]) for s in db.list_stages(tid)]


def done(tid, seq, summary="ok", verdict="pass"):
    out = "# Stage result\n```json\n" + json.dumps({"verdict": verdict, "summary": summary}) + "\n```"
    return db.complete_stage(tid, seq, 1, out)


def test_the_adviser_speaks_before_the_user_decides(team, rules):
    tid = started()
    t = plan(tid, ["source"], stages=WORK)
    assert roles_of(tid)[0] == (1, "legal", "running") and len(roles_of(tid)) == 4      # no click needed for an opinion
    assert "neue Datenquelle" in db.list_stages(tid)[0]["goal"] and t["plan"]["advised"] == []
    t = done(tid, 1, "Besser nicht: Die Seite verbietet es.")
    assert t["status"] == "plan_ready" and t["red_lines_open"] == ["source"]
    card = mirror.changes(t, db.list_stages(tid), None)[-1]
    assert "Besser nicht" in card["text"] and "hält hier an" in card["text"] and t["plan"]["advised"] == ["source"]
    assert db.request_next_stage(tid, 2, ok=["source"])["status"] == "running"


def test_found_in_the_change_not_named_by_anyone(team, rules):
    tid = started()
    assert plan(tid, [], stages=WORK)["status"] == "running"
    state(tid, repos={REPO: {"ahead": 1, "new_hosts": [["shop.de", "src/a.py"]]}})
    diff(tid, patch("web/imprint.html", "+x"))
    t = done(tid, 1)
    assert roles_of(tid) == [(1, "implementation-engineer", "done"), (2, "legal", "running"), (3, "reviewer", "pending"),
                             (4, "integration-ops", "pending")]
    goal = db.list_stages(tid)[1]["goal"]
    assert "neue Internet-Adresse shop.de (src/a.py)" in goal and "Impressum" in goal and "the change on the branch" in goal
    t = done(tid, 2, "Nur wenn die Seite zustimmt.")
    assert t["status"] == "plan_ready" and set(t["red_lines_open"]) == {"legal", "source"}
    assert "In der Änderung steckt: " in t["red_lines_text"] and "shop.de" in t["red_lines_text"]
    with pytest.raises(db.UserOnlyError):
        db.request_next_stage(tid, 3, agent=True)
    db.request_next_stage(tid, 3, ok=t["red_lines_open"])
    done(tid, 3)
    assert [r for _, r, _ in roles_of(tid)].count("legal") == 1                         # asked once about the same
    t = db.get_task(tid)
    card, button = mirror.changes({**t, "status": "plan_ready"}, db.list_stages(tid), None)[-1], mirror.available_actions(t, db.list_stages(tid))[0]
    for text in ("Impressum", "shop.de"):               # let through on the way, named again before it goes live
        assert text in card["text"] and text in button["confirm"]
    assert "Nur wenn die Seite zustimmt" in card["text"] and "ausrollen?" in button["confirm"]


def test_another_find_is_another_question_to_the_adviser(team, rules):
    tid = started()
    plan(tid, ["source"], stages=[WORK[0], WORK[0], *WORK])
    done(tid, 1)
    db.request_next_stage(tid, 2, ok=["source"])
    diff(tid)
    state(tid, repos={REPO: {"ahead": 1, "new_hosts": [["shop.de", "src/b.py"]]}})
    t = done(tid, 2)
    assert roles_of(tid)[2][1:] == ("legal", "running") and "shop.de (src/b.py)" in db.list_stages(tid)[2]["goal"]
    assert "neue Datenquelle oder" not in db.list_stages(tid)[2]["goal"] and t["red_lines_open"] == []
    done(tid, 3)
    state(tid, repos={REPO: {"ahead": 1, "new_hosts": [["shop.de", "src/a.py"]]}})      # the same one, now first seen elsewhere
    done(tid, 4)
    assert roles_of(tid)[4][1:] == ("implementation-engineer", "running")


def test_a_click_for_the_opinion_decides_nothing_yet(team, rules):
    tid = started()
    t = plan(tid, ["legal", "money"], stages=WORK)
    button = mirror.available_actions(t, db.list_stages(tid))[0]
    assert button["data"].endswith(":money") and "Rechtliches" not in button["confirm"]
    db.request_next_stage(tid, 1, ok=["money", "legal"])       # the web page sends all that is open
    t = done(tid, 1, "Besser nicht.")
    assert t["status"] == "plan_ready" and t["red_lines_open"] == ["legal"]


@pytest.mark.parametrize("breaks", ["rules", "state"])
def test_what_was_found_stays_when_it_cannot_be_read_again(team, rules, breaks):
    tid = started()
    plan(tid, [], stages=WORK)
    state(tid, repos={REPO: {"ahead": 1, "new_hosts": [["shop.de", "src/a.py"]]}})
    diff(tid)
    done(tid, 1)
    if breaks == "rules":
        good = click_rules.advisor
        rules("demo: [")
        assert good() == ""
    else:
        state(tid, repos={REPO: {"ahead": 1, "new_hosts": None}})
    t = done(tid, 2, "Besser nicht.")
    assert t["status"] == "plan_ready" and t["red_lines_open"] == ["source"]


def test_the_adviser_comes_back_after_a_crash_and_not_after_a_skip(team, rules):
    tid = started()
    plan(tid, ["legal"], stages=WORK)
    db.fail_stage(tid, 1, 1, "crashed")
    db.request_plan(tid)
    plan(tid, ["legal"], stages=WORK)
    assert roles_of(tid)[1][1:] == ("legal", "running")
    tid = started()
    plan(tid, ["legal"], stages=WORK)
    db.fail_stage(tid, 1, 1, "crashed")
    db.skip_stage(tid, 1)
    db.request_next_stage(tid, 2, ok=["legal"])
    done(tid, 2)
    assert roles_of(tid)[2][1:] == ("reviewer", "running")


def test_the_planners_own_adviser_is_enough(team, rules):
    tid = started()
    plan(tid, [], stages=[WORK[0], {"role": "legal", "goal": "x"}, *WORK[1:]])
    state(tid, repos={REPO: {"ahead": 1, "new_hosts": [["shop.de", "src/a.py"]]}})
    diff(tid)
    done(tid, 1)
    t = done(tid, 2)
    assert [r for _, r, _ in roles_of(tid)].count("legal") == 1 and t["status"] == "plan_ready"


def test_taken_out_again_it_no_longer_holds(team, rules):
    tid = started()
    plan(tid, [], stages=[WORK[0], *WORK])
    state(tid, repos={REPO: {"ahead": 1, "new_hosts": [["shop.de", "src/a.py"]]}})
    diff(tid)
    done(tid, 1)
    state(tid, repos={REPO: {"ahead": 1, "new_hosts": []}})
    assert done(tid, 2)["status"] == "running" and db.get_task(tid)["plan"]["found"] == {}


@pytest.mark.parametrize("own,level,asked", [(0, "full-bots", True), (0, "off", False)])
def test_the_users_own_task_goes_on_after_the_opinion(team, rules, own, level, asked):
    tid = started(own, level)
    t = plan(tid, ["legal"], stages=WORK)
    assert (roles_of(tid)[0][1] == "legal") == asked and t["red_lines_open"] == []
    if asked:
        assert done(tid, 1)["status"] == "running"


def test_money_waits_even_for_the_opinion(team, rules):
    tid = started()
    assert plan(tid, ["legal", "money"], stages=WORK)["status"] == "plan_ready" and roles_of(tid)[0] == (1, "legal", "pending")


@pytest.mark.parametrize("text", ["demo: {rules: []}", "demo: {advisor: nobody}", "demo: {advisor: implementation-engineer}"])
def test_without_an_adviser_the_user_is_asked_at_once(team, rules, text):
    rules(text)
    tid = started()
    assert plan(tid, ["legal"], stages=WORK)["status"] == "plan_ready" and len(roles_of(tid)) == 3


def test_the_adviser_does_not_count_against_the_limit_of_stages(team, rules):
    tid = started()
    for limit in (3, 6):
        tid = started()
        t = plan(tid, ["legal"], stages=WORK, max_stages=limit)
        assert len(roles_of(tid)) == 4 and t["plan"]["max_stages"] == limit + 1 and t["status"] == "running"


def test_a_new_plan_does_not_take_a_red_line_back(team, rules):
    rules("demo: {rules: []}")
    tid = started()
    plan(tid, ["security"], stages=WORK)
    db.request_next_stage(tid, 1, ok=["security"])
    done(tid, 1, verdict="fail")
    t = plan(tid, [], stages=WORK)
    assert t["plan"]["touches"] == ["security"] and t["status"] == "running"     # the work goes on, the release is the user's
    assert "Sicherheit" in why_release(tid)


def why_release(tid):
    sql("UPDATE task_stages SET status='done', verdict='pass' WHERE task_id=? AND role<>'integration-ops'", tid)
    sql("UPDATE tasks SET status='plan_ready' WHERE id=?", tid)
    return why(tid)


def test_words_in_titles():
    for title, line in (("Neuen Markt als Datenquelle anbinden", "source"), ("Bot-Wall umgehen", "source"), ("Google Analytics einbauen", "privacy"),
                        ("Bon-Fotos länger speichern", "privacy"), ("Affiliate-Links einbauen", "legal"), ("Shop-Logos in den Kacheln", "legal")):
        assert line in red_lines.words(title), title
    for title in ("Preis falsch gelesen: 500 g statt 5 kg", "Tests: neue Quelle ohne Test", "Quelle liefert seit gestern nichts mehr"):
        assert not red_lines.words(title) & set(red_lines.ADVICE), title
