"""What the lead autopilot must not start on its own, and where a task it
started waits for the user (docs/TASKS-V2.md; user 2026-12-27).

Locked is what cannot be taken back or really hurts: real money, costs,
security, lost data. Wrong data that users see is no such thing where the
project says so (``autopilot.allow`` in projects.yaml): it should be put right
quickly. The words are only a net under the lead's and the planner's own
answer; they were measured on about 1,000 past tasks.
"""

from __future__ import annotations

import re
from typing import Any, Optional

TOUCHES = {"money": "echtes Geld", "costs": "Kosten oder Abo", "security": "Sicherheit", "delete": "Löschen ohne Rückweg",
           "live_data": "Live-Daten", "legal": "Rechtstexte", "publish": "Veröffentlichen"}
# A project may only release this one; the others hold everywhere.
ALLOWABLE = ("live_data",)
# In a plan these stop a self-started task before its next stage. The rest
# only takes effect at the release, and that is the user's click anyway.
HOLD = ("money", "costs", "security", "delete")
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
    ("legal", r"^JUR\b|datenschutz|impressum|nutzungsbedingung|\bAGBs?\b|rechtstext|privacy policy|terms of service"),
)
# The lead's note is free text: only what can hardly mean anything else.
_NOTE = r"(?<!kein )(?<!keine )(?<!keinen )(?<!ohne )(echt(es )?geld|live[ -]?(strateg|konto|depot|handel)|live schalten|scharf ?schalten|zahlung auslösen|TRADING_MODE)"


def words(title: str, note: str = "") -> set[str]:
    """The red lines the wording names."""
    hit = {name for name, rx in _WORDS if re.search(rx, title, re.I)}
    if title.lower().startswith("tests:"):      # work on tests alone changes no login and no text
        hit -= {"security", "legal"}
    return hit | ({"money"} if re.search(_NOTE, note, re.I) else set())


def from_plan(value: Any) -> list[str]:
    """The planner's ``touches``; missing or not readable = [UNKNOWN]."""
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        return [UNKNOWN]
    got = {v.strip().lower() for v in value} - {"", "none"}
    return sorted({v if v in TOUCHES else UNKNOWN for v in got})


def open_in(task: dict) -> list[str]:
    """What the plan of a self-started task touches and the user has not
    seen yet. A plan from before this rule says nothing and goes on."""
    plan = task.get("plan") or {}
    touches: Optional[list] = plan.get("touches")
    if not task.get("self_started") or touches is None:
        return []
    seen = plan.get("touches_ok") or []
    return [t for t in touches if (t in HOLD or t == UNKNOWN) and t not in seen]


def sentence(touches: list[str]) -> str:
    """For the user: why the task waits ("" = it does not)."""
    named = ", ".join(TOUCHES[t] for t in touches if t in TOUCHES)
    parts = [f"Der Plan berührt: {named}."] if named else []
    if UNKNOWN in touches:
        parts.append("Der Planer hat nicht klar angegeben, was der Plan berührt.")
    return " ".join(parts)
