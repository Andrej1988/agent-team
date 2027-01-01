"""Code that later deletes users' data for good ("erase"): the project's checker
confirms exactly this change, then nobody has to tap."""

from __future__ import annotations

import dataclasses
import json

import pytest

from agent_team.tasks import agent_roles, autorelease, click_rules, db, mirror, red_lines
from agent_team.worker import pipeline
from test_autoclose import env, sql, state  # noqa: F401
from test_autorelease import CODE, REPO, diff, on, ready, why  # noqa: F401
from test_autostart import plan
from test_click_rules import WORK, patch, roles_of, rules, started, team  # noqa: F401
from test_wording import built, done

RULES = r"""
demo:
  advisor: legal
  checker: security
  rules:
    - {line: legal, what: Rechtstext, files: 'web/privacy\.html$'}
    - {line: erase, what: kürzere Frist, smaller: 'KEEP_DAYS'}
"""
GONE = patch("src/receipts.py", "+    db.execute('DELETE FROM receipts WHERE user_id = ?', uid)")
CHECK = "deletes_right"


@pytest.fixture()
def checked(team, rules, monkeypatch):  # noqa: F811
    rules(RULES)
    roles = agent_roles.current()
    more = dataclasses.replace(roles, ROLES=(*roles.ROLES, dataclasses.replace(roles.ROLE_BY_ID["legal"], id="security", label="Security")))
    monkeypatch.setattr(agent_roles, "current", lambda: more)


def test_the_checker_comes_before_the_review_and_confirms(checked):
    tid = started()
    assert plan(tid, ["erase"], stages=WORK)["status"] == "running"          # building waits for nobody
    built(tid, GONE)
    done(tid, 1)
    assert roles_of(tid)[1][1:] == ("security", "running") and CHECK in db.list_stages(tid)[1]["goal"]
    t = done(tid, 2, deletes_right=True)
    assert roles_of(tid)[2][1:] == ("reviewer", "running") and t["plan"]["erase_ok"] == click_rules.change_in_task(tid) != ""
    assert [r for _, r, _ in roles_of(tid)].count("security") == 1


@pytest.mark.parametrize("said", [{}, {"deletes_right": "true"}, {"deletes_right": 1}])
def test_without_a_clear_word_nothing_is_confirmed_and_nobody_asked_twice(checked, said):
    tid = started()
    plan(tid, ["erase"], stages=WORK)
    built(tid, GONE)
    done(tid, 1)
    t = done(tid, 2, **said)
    assert t["plan"]["erase_ok"] == "" and roles_of(tid)[2][1:] == ("reviewer", "running")


def test_a_shorter_period_is_found_in_the_change(checked):
    tid = started()
    plan(tid, [], stages=WORK)
    built(tid, patch("src/config.py", "-KEEP_DAYS = 30", "+KEEP_DAYS = 7"))
    done(tid, 1)
    assert roles_of(tid)[1][1:] == ("security", "running")


NEAR = click_rules.parse({"rules": [{"line": "erase", "what": "x", "files": r"\.py$", "near": r"\bdelete\("}]}).rules


@pytest.mark.parametrize("lines,hit", [
    # The condition of a deletion, whose own line stays as it is.
    ((" db.execute(delete(Feedback).where(", "-    Feedback.done_at < now - KEEP))", "+    Feedback.done_at > now - KEEP))"), True),
    # A comment, an empty line, a line that only moved.
    ((" db.execute(delete(Feedback).where(", "-    # old", "+    # new", "+", "+   "), False),
    (("-    rows = session.scalars(select(Feedback).where(MINE))", " x = 1", "@@ -9 +9 @@", " delete(Feedback)",
      "+    rows = session.scalars(select(Feedback).where(MINE))"), False),
    # In another place of the file.
    ((" db.execute(delete(Feedback))", " y = 2", "@@ -90 +90 @@", " x = 1", "-a = 1", "+a = 2"), False),
])
def test_what_stands_beside_a_deletion(lines, hit):
    assert bool(click_rules.in_changes(click_rules.read(patch("src/feedback.py", *lines)), NEAR)) == hit


def test_only_when_all_is_built_and_again_after_another_change(checked):
    tid = started()
    plan(tid, ["erase"], stages=[WORK[0], WORK[0], *WORK[1:]])
    built(tid, GONE)
    done(tid, 1)
    assert roles_of(tid)[1][1:] == ("implementation-engineer", "running")
    done(tid, 2)
    assert roles_of(tid)[2][1:] == ("security", "running")


def test_asked_again_when_the_work_went_on_after_it(checked):
    tid = started()
    plan(tid, ["erase"], stages=[WORK[0], {"role": "security", "goal": "Look."}, WORK[0], *WORK[1:]])
    built(tid, GONE)
    done(tid, 1)
    done(tid, 2, deletes_right=True)
    built(tid, GONE + patch("tests/test_x.py", "+assert gone"))
    sql("UPDATE task_stages SET status='pending' WHERE task_id=? AND seq=3", tid)       # tests alone: its word still holds
    with db._tx() as cx:
        db._checkup(cx, tid, db._now(), click_rules.change_in_task(tid))
    assert [r for _, r, _ in roles_of(tid)].count("security") == 1
    sql("UPDATE task_stages SET status='running' WHERE task_id=? AND seq=3", tid)
    built(tid, GONE + CODE)
    done(tid, 3)
    assert roles_of(tid)[3][1:] == ("security", "running")
    t = done(tid, 4)
    assert t["plan"]["erase_ok"] == ""                                                  # this time without the word


def test_a_planned_checker_is_told_instead_of_a_second_one(checked):
    tid = started()
    plan(tid, ["erase"], stages=[WORK[0], {"role": "security", "goal": "Look at it."}, *WORK[1:]])
    built(tid, GONE)
    done(tid, 1)
    goal = db.list_stages(tid)[1]["goal"]
    assert roles_of(tid)[1][1:] == ("security", "running") and goal.startswith("Look at it.") and goal.count("deletes_right") == 1
    done(tid, 2, deletes_right=True)
    assert roles_of(tid)[2][1:] == ("reviewer", "running")


def test_not_asked_where_nothing_is_erased_or_nobody_can_say(checked, rules):  # noqa: F811
    tid = started()
    plan(tid, [], stages=WORK)
    built(tid, CODE)
    done(tid, 1, deletes_right=True)
    assert "security" not in [r for _, r, _ in roles_of(tid)] and db.get_task(tid)["plan"]["erase_ok"] == ""
    rules(RULES.replace("  checker: security\n", ""))
    tid = started()
    plan(tid, ["erase"], stages=WORK)
    built(tid, GONE)
    done(tid, 1)
    assert "security" not in [r for _, r, _ in roles_of(tid)]


def confirmed(text=GONE, touches=("erase",), said=None, title="Konto löschen entfernt auch die Bons"):
    tid = ready(title, touches)
    diff(tid, text)
    ok = click_rules.change(f"##### {REPO} (main...task/{tid})\n a | 2 +-\n\n{text}") if said is None else said
    sql("UPDATE tasks SET plan_json=? WHERE id=?", json.dumps({**db.get_task(tid)["plan"], "erase_seen": ok, "erase_ok": ok}), tid)
    return tid


def test_goes_live_by_itself_and_says_so(on, rules, monkeypatch):  # noqa: F811
    rules(RULES)
    monkeypatch.setattr(mirror, "_opinion", lambda stages, of=None: "Security: nur eigene Bons.")
    tid = confirmed()
    assert why(tid) == "" and autorelease.tick() == tid
    assert "was die App künftig löscht. Security: nur eigene Bons." in on.posts[0]["text"]


@pytest.mark.parametrize("over,reason", [
    ({"said": ""}, "betrifft: was die App löscht"), ({"said": click_rules.PLANNED}, "was die App löscht"), ({"said": "0" * 64}, "Löschen von Daten"),
    ({"touches": ("delete", "erase")}, "betrifft: Löschen ohne Rückweg"),
    ({"text": GONE + patch("src/x.py", "+TRUNCATE receipts")}, "Löschen von Daten"),
    ({"text": GONE + patch("sql/x.sql", "+DELETE FROM receipts;")}, "Datenbank-Schema"),
    ({"text": patch("src/config.py", "-KEEP_DAYS = 30", "+KEEP_DAYS = 7"), "touches": (), "said": ""}, "kürzere Frist"),
    ({"text": GONE + patch("web/privacy.html", "+x")}, "Rechtstext")])
def test_what_stays_the_users_click(on, rules, over, reason):  # noqa: F811
    rules(RULES)
    assert reason in why(confirmed(**over))


@pytest.mark.parametrize("path,line,hit", [
    ("web/list.html", '+  <span class="block truncate">{{ r.title }}</span>', False), ("web/app.css", "+.truncate{overflow:hidden}", False),
    ("web/List.tsx", '+  <p className="truncate">', False), ("web/list.html", "+  TRUNCATE receipts", True), ("web/list.html", "+  delete from receipts", True),
    ("src/x.py", "+  handle.truncate()", True), ("src/x.py", '+  cx.execute("truncate receipts")', True), ("tools/x.sh", "+  psql -c 'truncate receipts'", True)])
def test_a_text_cut_short_on_a_page_is_no_deletion(on, path, line, hit):  # noqa: F811
    """`truncate` is a style class there: every rebuilt style sheet was the user's click."""
    tid = ready()
    diff(tid, patch(path, line))
    assert ("Löschen von Daten" in why(tid)) is hit


def test_a_change_after_the_word_stays_the_users(on, rules):  # noqa: F811
    rules(RULES)
    tid = confirmed()
    diff(tid, GONE + CODE)
    assert "was die App löscht" in why(tid)
    diff(tid, GONE)
    assert why(tid) == ""


def test_planner_and_lead_know_every_line():
    from agent_team.worker import lead
    assert all(f'"{t}"' in lead.TOUCHES_NOTE for t in red_lines.TOUCHES)
    assert all(f'"{t}"' in pipeline.PLAN_TOUCHES for t in red_lines.TOUCHES if t != "publish")


def test_the_card_shows_what_the_checker_said(on, rules, monkeypatch):  # noqa: F811
    rules(RULES)
    monkeypatch.setattr(db, "is_checker", lambda s: s["seq"] == 1)
    tid = confirmed(said="")
    sql("UPDATE task_stages SET summary='Nein: trifft auch geteilte Listen.' WHERE task_id=? AND seq=1", tid)
    card = mirror.changes(db.get_task(tid), db.list_stages(tid), None)[-1]
    assert "Freigabe nötig" in card["title"] and "trifft auch geteilte Listen" in card["text"]
