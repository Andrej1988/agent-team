"""Legal texts that change in their wording alone, or only in the users' favour,
need no click: the adviser confirms exactly this change, and code sets the
limits of what it may confirm."""

from __future__ import annotations

import json

import pytest

from agent_team import projects
from agent_team.tasks import autorelease, click_rules, db, mirror, red_lines
from agent_team.worker import pipeline
from test_autoclose import env, sql, state  # noqa: F401
from test_autorelease import CODE, REPO, diff, on, ready, why  # noqa: F401
from test_autostart import plan
from test_click_rules import WORK, patch, roles_of, rules, started, team  # noqa: F401

RULES = r"""
demo:
  advisor: legal
  rules:
    - {line: legal, wording: true, what: Rechtstext, files: 'web/(privacy|imprint)\.html$'}
    - {line: legal, wording: strict, what: Bedingungen, files: 'web/contract\.html$'}
    - {line: legal, wording: true, what: Hinweis, files: 'web/.*\.(html|js)$', changed: 'no guarantee|we store'}
    - {line: legal, what: Werbung, files: 'web/.*\.html$', added: 'sponsored'}
    - {line: source, what: neue Quelle, new_files: 'src/sources/[^/]+\.py$'}
    - {line: privacy, what: Speicher im Browser, added: 'localStorage\.setItem'}
"""
TEXT = patch("web/privacy.html", "-<p>As of 28. December 2026. We keep your list for 30 days.</p>",
             "+<p>As of 30. December 2026. Your list is kept by us for 30 days.</p>")


@pytest.fixture()
def texts(rules):  # noqa: F811
    rules(RULES)


def done(tid, seq, verdict="pass", attempt=1, **more):
    out = "# Stage result\n```json\n" + json.dumps({"verdict": verdict, "summary": f"ok {seq}", **more}) + "\n```"
    return db.complete_stage(tid, seq, attempt, out)


def built(tid, text):
    diff(tid, text)
    state(tid, repos={REPO: {"ahead": 1, "new_hosts": []}})


LESS = patch("web/privacy.html", "-We keep your list for 30 days.", "+We keep your list for 7 days.")


@pytest.mark.parametrize("change,may", [
    (TEXT, True), (TEXT + CODE, True), (LESS, "less"), (LESS + TEXT, "less"),
    (patch("web/list.html", "-no guarantee for prices", "+no guarantee for any price"), True),
    (patch("web/list.js", "-  hint = 'no guarantee'", "+  hint = 'no guarantee for prices'", "+  size = 14"), True),   # the notice, not the code around it
    (patch("web/privacy.html", '-<h2 class="mt-2">Data</h2>', '+<h3 class="mt-4">Data</h3>'), True),
    (patch("web/privacy.html", "-kept for 30 days", "+kept for 90 days"), False),
    (patch("web/privacy.html", "+After 7 days it is deleted"), "less"),
    (patch("web/privacy.html", "-gelöscht nach 2&nbsp;Wochen, Fotos nach 3 Tagen", "+gelöscht nach 10 Tagen, Fotos nach 3 Tagen"), "less"),
    (patch("web/privacy.html", "-nach 10 Tagen", "+nach 2 Wochen"), False),
    (patch("web/privacy.html", "-lists for 90 days, photos for 7 days", "+lists for 30 days, photos for 14 days"), False),
    (patch("web/privacy.html", "-kept for 30 days", "+kept as long as we need it"), False),
    (patch("web/privacy.html", "-up to 30 lists for 30 days", "+up to 40 lists for 7 days"), False),
    (patch("web/privacy.html", "-deleted (Art. 6)", "+deleted (Art. 17 Abs. 1, § 5)"), True),
    (patch("web/privacy.html", "-kept until 31.12.2027", "+kept until 31.12.2028"), False),
    (patch("web/imprint.html", "-<a href='mailto:a@shop.test'>", "+<a href='mailto:b@shop.test'>"), False),
    (patch("web/privacy.html", '-see <a href="https://a.test/x">', '+see <a href="https://b.test/x">'), False),
    (TEXT + patch("web/list.html", "+sponsored"), False),
    (CODE, False)])
def test_what_the_adviser_may_confirm(on, texts, change, may):  # noqa: F811
    name = click_rules.wording(change)
    assert ("less" if name.startswith(click_rules.LESS) else bool(name)) == may


P = "web/privacy.html"


@pytest.mark.parametrize("change,may", [
    # Periods in words count like those in digits.
    (patch(P, "-Bons speichern wir sechs Monate.", "+Bons speichern wir zwölf Monate."), False),
    (patch(P, "-Bons speichern wir zwölf Monate.", "+Bons speichern wir sechs Monate."), "less"),
    (patch(P, "-Bons speichern wir sechs Monate.", "+Wir heben Bons 6 Monate auf."), True),
    (patch(P, "-Bons speichern wir ein Jahr.", "+Bons speichern wir unbegrenzt."), False),
    (patch(P, "-Bons speichern wir unbegrenzt.", "+Bons speichern wir ein halbes Jahr."), "less"),
    (patch(P, "-Bons löschen wir nach einem Jahr.", "+Bons werden nicht gelöscht."), False),
    (patch(P, "-Bons löschen wir.", "+Bons bleiben dauerhaft gespeichert."), False),
    (patch(P, "-Nach 30 Tagen löschen wir Bons.", "+Nach 30 Tagen werden Bons dauerhaft gelöscht."), True),
    (patch(P, "-eine 14-tägige Frist", "+eine Frist von zwei Wochen"), True),
    (patch(P, "-eine 14-tägige Frist", "+eine dreimonatige Frist"), False),
    (patch(P, "-kept for a year", "+kept for half a year"), "less"),
    (patch(P, "-kept for half a year", "+kept for a year"), False),
    (patch(P, "-höchstens 30 Tage", "+mindestens 30 Tage"), False),
    (patch(P, "-nach einigen Tagen", "+nach einigen Monaten"), False),
    # Two that changed places.
    (patch(P, "-Protokolle löschen wir nach 30 Tagen.", "-Bons löschen wir nach 7 Tagen.",
           "+Protokolle löschen wir nach 7 Tagen.", "+Bons löschen wir nach 30 Tagen."), False),
    (patch(P, "-<td>30 Tage</td>", "-<td>Bons</td>", "-<td>7 Tage</td>", "+<td>7 Tage</td>", "+<td>Bons</td>", "+<td>30 Tage</td>"), False),
    (patch(P, "-Protokolle 90 Tage, Bons 30 Tage", "+Protokolle 30 Tage, Bons 60 Tage"), False),
    (patch(P, "-Liste an a@x.test, Bons an b@x.test", "+Liste an b@x.test, Bons an a@x.test"), False),
    # A sentence over two lines, and half of it in a line that did not change.
    (patch(P, "-Bons löschen wir nach 30", "-Tagen.", "+Bons löschen wir nach 30", "+Monaten."), False),
    (patch(P, "-Tagen löschen wir sie.", "+Monaten löschen wir sie."), False),
    (patch(P, "-Bons löschen wir nach sechs", "+Bons löschen wir nach zwölf"), False),
    (patch(P, "-Bons löschen wir nach sechs", "-Monaten.", "+Nach sechs Monaten", "+löschen wir Bons."), True),
    (patch(P, "-Bons löschen wir nach <strong>30</strong> Tagen.", "+Bons löschen wir nach <strong>30</strong> Monaten."), False),
    (patch(P, "-Bons löschen wir nach <strong>30</strong> Tagen.", "+Nach <em>30</em>&nbsp;Tagen löschen wir Bons."), True),
    # A whole sentence may move.
    (patch(P, "-Protokolle des Servers heben wir für die Fehlersuche höchstens 7 Tage auf.", "-Bons 30 Tage.",
           "+Bons 30 Tage.", "+Protokolle des Servers heben wir für die Fehlersuche höchstens 7 Tage auf."), True),
    # A second period, longer than the one it replaces.
    (patch(P, "-Bons 30 Tage", "+Bons 7 Tage, Rechnungen ein Jahr"), False),
])
def test_what_a_text_states(on, texts, change, may):  # noqa: F811
    name = click_rules.wording(change)
    assert ("less" if name.startswith(click_rules.LESS) else bool(name)) == may


@pytest.mark.parametrize("old,new,may", [
    # Every number in words, with something between it and its unit, in any spelling.
    ("nach vierzig Tagen", "nach fünfzig Tagen", False), ("nach vierzig Tagen", "nach neunzig Tagen", False),
    ("nach fünfundvierzig Tagen", "nach neunundneunzig Tagen", False), ("nach neunzehn Monaten", "nach dreizehn Monaten", "less"),
    ("nach hundertachtzig Tagen", "nach hundertneunzig Tagen", False), ("nach dreissig Tagen", "nach 30 Tagen", True),
    ("after forty-five days", "after ninety-five days", False), ("nach sechs vollen Monaten", "nach sechs vollen Jahren", False),
    ("nach sechs Monaten", "nach sechs vollen Monaten", True), ("nach 30 Kalendertagen", "nach 30 Kalendermonaten", False),
    ("nach 30 Kalendertagen", "nach 30 Werktagen", False), ("nach 6 (sechs) Monaten", "nach 6 (sechs) Jahren", False),
    ("nach 30 Tagen", "nach 1.000 Tagen", False), ("nach 1.000 Tagen", "nach 1000 Tagen", True), ("nach 6 Std.", "nach 6 Wo.", False),
    ("sechs Mo&shy;nate", "zwölf Mo&shy;nate", False), ("eine dreimonatige Frist", "eine viermonatige Frist", False),
    ("wöchentlich gelöscht", "monatlich gelöscht", False), ("monatlich gelöscht", "täglich gelöscht", "less"),
    # Turned round.
    ("höchstens 7 Tage", "länger als 7 Tage", False), ("höchstens 7 Tage", "nicht länger als 7 Tage", True),
    ("bis zu 30 Tage", "über 30 Tage", False), ("bis zu 30 Tage", "ab 30 Tagen", False), ("Listen über 30 Tage", "Über 30 Tage reichen Listen", True),
    ("Sicherungen &le; 3 Monate", "Sicherungen &ge; 3 Monate", False), ("spätestens nach 12 Monaten", "nicht vor 12 Monaten", False),
    ("ab 16 Jahren", "ab 13 Jahren", False), ("mindestens 30 Tage", "mindestens 7 Tage", False), ("frühestens nach 30 Tagen", "nach frühestens 30 Tagen", True),
    ("30 Tage", "30 Tage, danach zeitlich unbeschränkt", False), ("30 Tage", "30 Tage und danach, solange dein Konto besteht", False), ("solange du ein Konto hast", "bis du dein Konto löschst", True),
    ("Fotos speichern wir nicht.", "Fotos speichern wir 7 Tage.", False), ("Wir speichern keine Fotos.", "Fotos speichern wir nicht.", True),
    # A unit without a number.
    ("bis zum Ende des Tages", "bis zum Ende des Jahres", False), ("bis Monatsende", "bis Jahresende", False),
    ("nach drei Jahren", "nach drei Jahren zum Jahresende", False), ("am selben Tag", "noch am selben Tag", True),
    # At once is a period of no hours, where something is stored or deleted.
    ("Fotos löschen wir sofort.", "Fotos löschen wir nach 30 Tagen.", False), ("Fotos löschen wir unverzüglich.", "Fotos löschen wir.", False),
    ("Fotos löschen wir direkt nach dem Auslesen.", "Fotos löschen wir 14 Tage nach dem Auslesen.", False),
    ("Fotos löschen wir nach 30 Tagen.", "Fotos löschen wir sofort.", "less"), ("Du kannst loslegen.", "Du kannst sofort loslegen.", True),
    # Addresses without an @ or a scheme.
    ("post(at)a-shop.test", "post(at)b-shop.test", False), ("siehe a-shop.de", "siehe b-shop.de", False),
])
def test_periods_in_every_form(on, texts, old, new, may):  # noqa: F811
    name = click_rules.wording(patch(P, "-" + old, "+" + new))
    assert ("less" if name.startswith(click_rules.LESS) else bool(name)) == may


def test_in_the_terms_a_shorter_period_is_no_favour(on, texts):  # noqa: F811
    for path, less in ((P, True), ("web/contract.html", False)):
        assert click_rules.wording(patch(path, "-Es gilt eine Frist von vier Wochen.", "+Eine Frist von 4 Wochen gilt."))
        shorter = click_rules.wording(patch(path, "-Es gilt eine Frist von vier Wochen.", "+Es gilt eine Frist von einer Woche."))
        assert shorter.startswith(click_rules.LESS) if less else shorter == ""


def test_the_name_of_a_change(on, texts):  # noqa: F811
    name = click_rules.wording
    assert name("") == click_rules.PLANNED
    head = "##### shop (main...task/7)\n"
    a = name(head + TEXT)
    assert a == name(head + TEXT.replace("@@ -1 +1 @@", "@@ -90 +93 @@\n moved")) != ""      # the live branch went on
    assert a == name(head + TEXT + patch("tests/test_x.py", "+a"))
    assert a != name(head + TEXT + CODE) and a != name(head + TEXT.replace("kept by us", "kept"))
    assert a != name("##### other (main...task/7)\n" + TEXT)
    moved = "diff --git a/tests/x.py b/src/x.py\nrename from tests/x.py\nrename to src/x.py\n"
    pic = "diff --git a/web/a.png b/web/a.png\nindex 1..2 100644\nBinary files differ\n"
    assert len({a, name(head + TEXT + moved), name(head + TEXT + pic), name(head + TEXT + pic.replace("1..2", "1..3"))}) == 4


def test_a_reworded_text_goes_through_without_the_user(team, texts):  # noqa: F811
    tid = started()
    assert plan(tid, [], stages=WORK)["status"] == "running"
    built(tid, TEXT)
    done(tid, 1)
    assert roles_of(tid)[1][1:] == ("legal", "running") and "wording_only" in db.list_stages(tid)[1]["goal"]
    t = done(tid, 2, wording_only=True)
    assert roles_of(tid)[2][1:] == ("reviewer", "running") and t["red_lines_open"] == []
    assert "wording alone" in pipeline.red_lines_section(t, release=True, auto=True)


@pytest.mark.parametrize("said", [{}, {"wording_only": False}, {"wording_only": "true"}, {"wording_only": 1}])
def test_without_a_clear_word_the_user_decides(team, texts, said):  # noqa: F811
    tid = started()
    plan(tid, [], stages=WORK)
    built(tid, TEXT)
    done(tid, 1)
    t = done(tid, 2, **said)
    assert t["status"] == "plan_ready" and t["red_lines_open"] == ["legal"] and not red_lines.text_confirmed(t["plan"])
    assert "wording alone" not in pipeline.red_lines_section(t, release=True)


@pytest.mark.parametrize("text,said,ok", [
    (LESS, "in_users_favour", True), (TEXT, "in_users_favour", True), (LESS, "wording_only", False)])
def test_a_change_in_the_users_favour(team, texts, text, said, ok):  # noqa: F811
    tid = started()
    plan(tid, [], stages=WORK)
    built(tid, text)
    done(tid, 1)
    goal = db.list_stages(tid)[1]["goal"]
    assert "in_users_favour" in goal and ("wording_only" in goal) is (text == TEXT)
    t = done(tid, 2, **{said: True})
    assert t["red_lines_open"] == ([] if ok else ["legal"])
    assert ("only in the users' favour" in pipeline.red_lines_section(t, release=True)) is ok


def test_its_word_does_not_count_beyond_the_limits(team, texts):  # noqa: F811
    tid = started()
    plan(tid, [], stages=WORK)
    built(tid, patch("web/privacy.html", "-kept for 30 days", "+kept for 90 days"))
    done(tid, 1)
    assert "wording_only" not in db.list_stages(tid)[1]["goal"]
    t = done(tid, 2, wording_only=True, in_users_favour=True)
    assert t["status"] == "plan_ready" and t["red_lines_open"] == ["legal"]


def test_only_the_adviser_has_a_word(team, texts):  # noqa: F811
    tid = started()
    plan(tid, [], stages=WORK)
    built(tid, TEXT)
    done(tid, 1, wording_only=True)
    assert db.get_task(tid)["plan"]["wording_ok"] == "" and roles_of(tid)[1][1:] == ("legal", "running")


def test_other_lines_stay_the_users(team, texts):  # noqa: F811
    tid = started()
    plan(tid, [], stages=WORK)
    built(tid, TEXT + patch("web/a.js", "+localStorage.setItem('seen', x)"))
    done(tid, 1)
    t = done(tid, 2, wording_only=True)
    assert t["status"] == "plan_ready" and t["red_lines_open"] == ["privacy"]


def test_another_change_is_seen_again(team, texts):  # noqa: F811
    tid = started()
    plan(tid, [], stages=[WORK[0], WORK[0], *WORK[1:]])
    built(tid, TEXT)
    done(tid, 1)
    done(tid, 2, wording_only=True)
    built(tid, TEXT.replace("kept by us", "kept"))
    done(tid, 3)
    assert roles_of(tid)[3][1:] == ("legal", "running")
    t = done(tid, 4)                                       # this time without the word
    assert t["status"] == "plan_ready" and t["red_lines_open"] == ["legal"]
    db.request_next_stage(tid, 5, ok=["legal"])
    assert [r for _, r, _ in roles_of(tid)].count("legal") == 2


def test_a_plan_for_a_rewording(team, texts):  # noqa: F811
    tid = started()
    plan(tid, ["legal"], stages=WORK)
    assert roles_of(tid)[0][1:] == ("legal", "running")
    t = done(tid, 1, wording_only=True)
    assert roles_of(tid)[1][1:] == ("implementation-engineer", "running")
    built(tid, TEXT)
    t = done(tid, 2)
    assert roles_of(tid)[2][1:] == ("legal", "running") and t["red_lines_open"] == ["legal"]      # now the real text
    t = done(tid, 3, wording_only=True)
    assert roles_of(tid)[3][1:] == ("reviewer", "running") and t["red_lines_open"] == []


def test_a_plan_for_a_rewording_that_became_something_else(team, texts):  # noqa: F811
    tid = started()
    plan(tid, ["legal"], stages=WORK)
    done(tid, 1, wording_only=True)
    built(tid, CODE)
    t = done(tid, 2)
    assert t["status"] == "plan_ready" and t["red_lines_open"] == ["legal"]


def confirmed(text=TEXT, touches=("legal",), title="Datenschutzerklärung klarer formulieren", said=None):
    """Reviewed, the adviser took part in stage 1."""
    tid = ready(title, touches)
    diff(tid, text)
    ok = click_rules.wording(f"##### {REPO} (main...task/{tid})\n a | 2 +-\n\n{text}") if said is None else said
    sql("UPDATE tasks SET plan_json=? WHERE id=?", json.dumps({**db.get_task(tid)["plan"], "wording": ok, "wording_ok": ok}), tid)
    sql("UPDATE task_stages SET role='legal', summary='Darf so gemacht werden: gleicher Inhalt.' WHERE task_id=? AND seq=1", tid)
    return tid


def test_goes_live_by_itself_and_says_so(on, texts, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mirror, "_opinion", lambda stages: "Jurist: gleicher Inhalt.")
    tid = confirmed()
    assert why(tid) == "" and autorelease.tick() == tid
    assert "nur im Wortlaut. Jurist: gleicher Inhalt." in on.posts[0]["text"]


def test_says_that_it_helps_the_users(on, texts, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mirror, "_opinion", lambda stages: "Jurist: kürzer gespeichert.")
    tid = confirmed(LESS)
    sql("UPDATE tasks SET plan_json=json_set(plan_json,'$.favour',json('true')) WHERE id=?", tid)
    assert autorelease.tick() == tid and "nur zugunsten der Nutzer. Jurist: kürzer gespeichert." in on.posts[0]["text"]


def test_nothing_is_said_where_no_text_changed(on, texts):  # noqa: F811
    assert autorelease.tick() is None
    ready()
    assert autorelease.tick() and "Wortlaut" not in on.posts[0]["text"]


@pytest.mark.parametrize("over,reason", [
    ({"said": ""}, "ändert Rechtstexte"), ({"said": click_rules.PLANNED}, "ändert Rechtstexte"), ({"said": "0" * 64}, "enthält: Rechtstext"),
    ({"touches": ("legal", "privacy")}, "betrifft: Nutzerdaten"), ({"title": "Einwilligung klarer formulieren"}, "betrifft: Nutzerdaten"),
    ({"text": TEXT + patch("web/terms.html", "+x")}, "ändert Rechtstexte (web/terms.html)"),       # no rule marks this one
    ({"text": TEXT + patch("web/a.js", "+localStorage.setItem('seen', x)")}, "Speicher im Browser")])
def test_what_stays_the_users_click(on, texts, over, reason):  # noqa: F811
    assert reason in why(confirmed(**over))


def test_a_change_after_the_word_stays_the_users(on, texts):  # noqa: F811
    tid = confirmed()
    diff(tid, TEXT + CODE)
    assert "Rechtliches" in why(tid) and "war beteiligt" in why(tid)
    diff(tid, TEXT)
    assert why(tid) == ""
    (projects.CONFIG_FILE.with_name("click-rules.yaml")).write_text("demo: [", encoding="utf-8")
    assert "Rechtliches" in why(tid) and "nicht geprüft" in why(tid)


@pytest.mark.parametrize("rule", ["{line: privacy, wording: true, what: x, files: a}", "{line: legal, wording: 'yes', what: x, files: a}",
                                  "{line: legal, wording: true, what: x}"])
def test_a_rule_that_makes_no_sense(rule):
    import yaml
    with pytest.raises(ValueError):
        click_rules.parse({"rules": [yaml.safe_load(rule)]})
