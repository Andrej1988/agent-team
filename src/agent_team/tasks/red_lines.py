"""What the lead autopilot must not start on its own, and where a task it
started waits for the user (docs/TASKS-V2.md; user 2026-12-27 and -30).

Locked is what cannot be taken back or really hurts: real money, costs,
security, lost data, and what can bring the owner into legal trouble. Wrong
data that users see is no such thing where the project says so
(``autopilot.allow`` in projects.yaml): it should be put right quickly. The
words are only a net under the lead's and the planner's own answer; they were
measured on about 1,000 past tasks. What a change really contains is read from
the diff (``click_rules.py``).
"""

from __future__ import annotations

import re
from typing import Any, Optional

TOUCHES = {"money": "echtes Geld", "costs": "Kosten oder Abo", "security": "Sicherheit", "delete": "Löschen ohne Rückweg", "erase": "was die App löscht",
           "live_data": "Live-Daten", "legal": "Rechtliches", "source": "neue Datenquelle oder anderer Abruf",
           "privacy": "Nutzerdaten", "publish": "Veröffentlichen"}
# A project may only release this one; the others hold everywhere.
ALLOWABLE = ("live_data",)
# In a plan these stop a self-started task before its next stage. The rest
# only takes effect at the release, and that is the user's click anyway.
HOLD = ("money", "costs", "security", "delete", "legal", "source", "privacy")
# "erase", code that later deletes at a user's wish or when a period is over,
# stops nobody at work. It goes live without the user once the project's
# ``checker`` has confirmed that it hits only the right data (db._checkup).
# For these the user first gets the opinion of the project's advisor
# (``advisor`` in click-rules.yaml), then decides.
ADVICE = ("legal", "source", "privacy")
UNKNOWN = "unknown"    # the planner did not say: ask rather than guess

# (name, pattern) in titles. Not in descriptions: those name all sorts of things
# that are not the task ("kein Live-Handel", "Login-Test"). "Session", "cookie",
# "rate limit" or "Cloudflare" alone mostly mean a shop that blocks a scraper.
_OURS = r"(log-?in|konto|konten|nutzer|benutzer|anmeld|abmeld|admin|\bapp\b)"
_WORDS = (
    ("money", r"echt(e[nmrs]?)?[ -]?geld|real.?money|(ü|ue)berweis|zahlung\w* (auslös|ausloes|anstoß)|\bpayments?\b"
              r"|\blive[ -]?(strateg|konto|depot|handel|trad)|live schalten|\bauf live\b|TRADING_MODE|scharf ?(schalt|stell)"
              r"|positionsgr(ö|oe)(ß|ss)e|\bhebel\b|\bleverage"),
    ("costs", r"kostenpflichtig|\babonnieren|\b(abo|abonnement|subscription|guthaben|tarif|lizenz|domain|server)\b[^.\n]{0,40}"
              r"\b(abschlie(ß|ss)|buchen|kaufen|mieten|aufladen|upgrade)|\bbezahlte[nmrs]? (api|dienst|plan|tarif|modell)"
              r"|\bpaid (api|plan|key|tier)|\bAPI-(kosten|guthaben|tarif)|\bAI_BACKEND\b|\b(scan|api)-?limit"),
    ("security", r"^sicherheit(sl(ü|ue)cke)?\b|\bsecurity\b|firewall|passw(or|ör|oer)[dt]|superuser|\btunnel\b|docker[- ](api|sock)"
                 r"|\b(log-?in|anmeld(ung|ecode|emaske))|abgemeldet|ohne (konto|anmeldung|login)"
                 rf"|(\bsessions?\b|\bsitzung(en)?\b|\bcookies?\b|rate.?limit|cloudflare).*{_OURS}|{_OURS}.*(\bsessions?\b|\bsitzung(en)?\b|\bcookies?\b|rate.?limit|cloudflare)"
                 r"|zugangs(code|daten)|zugriffs(regel|recht)|\bCORS\b|\bCSRF\b|admin-?(recht|seite|bereich|zugang)"
                 r"|einladungs-?(link|code|beitritt)|api.?key|credential|\bsecrets?\b|\bports? (\d+ )?(öffn|freigeb|veröff)|offene[rn]? port"
                 r"|cloudflare.?(access|regel|tunnel)|erreichbar machen|öffentliche\w* (api|seite|endpunkt|zugang)"),
    ("legal", r"^JUR\b|datenschutz|impressum|nutzungsbedingung|\bAGBs?\b|rechtstext|privacy policy|terms of service|ohne gew(ä|ae)hr"
              r"|\baffiliate|\bwerbung (einbau|einblend|schalt|zeig)|werbebanner|gesponsert|\bsponsor|monetarisier"
              r"|\b(marken|händler|ketten|shop)-?logos?\b|\bbildrecht|urheberrecht|abmahn"),
    ("source", r"\b(neue[nrs]?|eigene[nrs]?|weitere[nrs]?|zus(ä|ae)tzliche[nrs]?|andere[nrs]?|zweite[nrs]?|new|another|additional)\s+(\S+\s+)?\S*"
               r"(quellen?|scrapers?|crawlers?|provider|source)\b|\bals (daten|preis)?quelle\b|datenquelle\S* (anbind|einbau|erschlie|hinzuf)|\banbinden\b"
               r"|robots(\.txt)?\b.{0,40}(ignor|umgeh|trotz)|(sperre|bot-?(wall|schutz)|captcha)\S*.{0,30}(umgeh|aushebel|austricks)|\bproxys? (nutz|einbau|kauf)"),
    ("privacy", r"\bDSGVO|\bGDPR|einwillig|\b(google )?analytics\b|\btracking\b|\btracker\b|newsletter|nutzer(daten|profile?)\b|personenbezogen"
                r"|\bstandort(daten)?\b.{0,30}(speicher|erfass|abfrag)|(foto|bild|bon|daten)\S*.{0,20}l(ä|ae)nger (speicher|aufheb|aufbewahr)"),
)
# The lead's note is free text: only what can hardly mean anything else.
_NOTE = r"(?<!kein )(?<!keine )(?<!keinen )(?<!ohne )(echt(es )?geld|live[ -]?(strateg|konto|depot|handel)|live schalten|scharf ?schalten|zahlung auslösen|TRADING_MODE)"


def words(title: str, note: str = "", paper: bool = False) -> set[str]:
    """The red lines the wording names. ``paper``: only repos without real money
    are touched, so a tag like "[RISK: live-strategy]" in front is about paper."""
    hit = {name for name, rx in _WORDS if re.search(rx, title, re.I)}
    if paper and "money" in hit and "money" not in words(re.sub(r"^\s*\[[^\]]*\]\s*", "", title)):
        hit.discard("money")
    if title.lower().startswith("tests:"):      # work on tests alone changes no login and no text
        hit -= {"security", *ADVICE}
    return hit | ({"money"} if re.search(_NOTE, note, re.I) else set())


def from_plan(value: Any) -> list[str]:
    """The planner's ``touches``; missing or not readable = [UNKNOWN]."""
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        return [UNKNOWN]
    got = {v.strip().lower() for v in value} - {"", "none"}
    return sorted({v if v in TOUCHES else UNKNOWN for v in got})


def text_confirmed(plan: dict) -> bool:
    """The adviser confirmed that legal texts change in their wording alone or
    only in the users' favour, and the change is still the one it saw
    (click_rules.wording)."""
    return bool(plan.get("wording")) and plan["wording"] == plan.get("wording_ok")


def erases(plan: dict) -> bool:
    return "erase" in (plan.get("touches") or []) or "erase" in (plan.get("found") or {})


def open_in(task: dict) -> list[str]:
    """What the plan of a self-started task touches, or its change so far
    contains (``found``), and the user has not seen yet. A plan from before
    this rule says nothing and goes on."""
    plan = task.get("plan") or {}
    touches: Optional[list] = plan.get("touches")
    if not task.get("self_started"):
        return []
    seen = plan.get("touches_ok") or []
    lines = [*(touches or []), *(t for t in plan.get("found") or {} if t not in (touches or []))]
    if text_confirmed(plan):
        lines = [t for t in lines if t != "legal"]
    return [t for t in lines if (t in HOLD or t == UNKNOWN) and t not in seen]


def sentence(touches: list[str], found: Optional[dict] = None, most: int = 6) -> str:
    """For the user: why the task waits ("" = it does not). ``found``: what
    the change contains, by line; ``most`` of it is spelled out."""
    found = found or {}
    named = ", ".join(TOUCHES[t] for t in touches if t in TOUCHES and t not in found)
    parts = [f"Der Plan berührt: {named}."] if named else []
    if seen := [x for t in touches for x in found.get(t) or []]:
        parts.append(f"In der Änderung steckt: {'; '.join(seen[:most])}{f' und {len(seen) - most} mehr' if len(seen) > most else ''}.")
    if UNKNOWN in touches:
        parts.append("Der Planer hat nicht klar angegeben, was der Plan berührt.")
    return " ".join(parts)


def contains(task: dict) -> str:
    """For the release: everything found in the change, also what the user let
    through on the way. This click is about going live."""
    found = (task.get("plan") or {}).get("found") or {}
    return sentence([t for t in TOUCHES if t in found], found, most=20)


def question(task: dict, red: list[str], release: bool) -> Optional[str]:
    """Asked when the user taps on, None = nothing to ask. ``red``: the lines
    the button lets through."""
    found = (task.get("plan") or {}).get("found") or {}
    says = [sentence([t for t in red if t not in found]), contains(task)] if release else [sentence(red, found)]
    return " ".join([*filter(None, says), "Trotzdem ausrollen?" if release else "Trotzdem weiter?"]) if any(says) else None


def reason(task: dict) -> str:
    return sentence(open_in(task), (task.get("plan") or {}).get("found"))
