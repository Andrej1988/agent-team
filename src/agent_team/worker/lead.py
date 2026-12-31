"""Lead run — the team lead picks what to start next (Tasks v2).

``team.yaml``::

    scouts:
      - id: lead
        role: lead                 # roles/<role>.md is the persona
        lead: true                 # this module instead of a plain scout run
        every_hours: 24
        model: opus
        max_proposals: 3           # recommendations per run (incl. still open ones)
        channel: myproject-lead     # the project's lead channel

Runs on the scout schedule (one read-only headless session, budget pacer as
for scouts). It sees the ideas (``new`` / ``refined``), the running
pipelines, the parked backlog, recent results and the budget, and answers with a ``# Lead`` JSON
block. The worker then

- proposes the recommended tasks (``POST /propose`` — status "Zur Freigabe",
  a card with "Freigeben & starten" in the lead channel); a recommended
  backlog task is restored first (``/restore``), so an empty idea list does
  not leave the team idle while the backlog still holds work,
- tidies agent-made ideas: merge (``/merge``, closes it), done (``/done``),
  close — will not be done (``/close``), or park for later (``/park``,
  backlog); the user's own tasks get a card with that action instead,
- creates follow-up ideas that recently finished tasks name ("Folgetask",
  open points of the review) — each finished task is looked at once,
- looks into the open watchdog alerts (``GET /api/watchdog``): a real
  problem becomes a fix task with a "Freigeben & starten" card; noise or
  something already resolved becomes a card "Meldungen löschen" with the
  reason — deleting stays the user's tap (``/api/watchdog/dismiss/<key>``),
- proposes finished tasks for closing: one where nothing is open goes to
  ``POST /autoclose`` (the web app checks it and, switched on, closes it and
  writes the record; tasks/autoclose.py), every other one becomes a card,
- posts one summary message to the lead channel.

Between the daily runs a small one (``run_events``) looks only at tasks that
finished or stopped since: same rules and cards, no recommendations.

Starting stays the user's click — the start route refuses internal callers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Optional

import tasks_api

from .. import decisions, untrusted
from . import pipeline, scouts

log = logging.getLogger("tasks-worker")

LEAD_RE = re.compile(r"^#\s*Lead\s*\n```(?:json)?\s*\n(.*?)\n```", re.M | re.S)
SCOUT_MARK = "(Vorschlag des Scouts"
FOLLOW_MARK = "(Folge-Task von #"
CREATE_MAX = 12  # follow-up ideas per run; more are named on the card as not created
EVENT_CREATE_MAX = 6  # the same in a small run
FOLLOW_DAYS = 14
WATCHDOG_MAX = 120  # newest open alerts shown per run
ACTIVE = ("planning", "running", "plan_ready", "awaiting_input", "blocked")
BACKLOG_MAX = 60    # parked tasks shown per run (by prio, oldest first)
AUTOCLOSE_MAX = 5   # tasks the autopilot closes per run (the web app has the same cap)
EVENT_QUIET_S = 3600.0    # small run: the task chat was quiet this long (as the autopilot demands)
EVENT_GAP_S = 2 * 3600.0  # at least this long after the last run; what finishes meanwhile is bundled
EVENT_CHECK_S = 600.0     # how often the web app is asked for finished and stopped tasks
CARDS_MAX = 6             # open start cards looked at per card run
CARD_AGAIN_S = 24 * 3600.0  # an unchanged card is looked at again after this long …
CARD_RETRY_S = 3600.0     # … or this, when a run gave no answer about it
CLOSEOUT_MAX = 25   # done-but-not-closed tasks looked at per run (newest first, each once)


def from_scout(task: dict) -> bool:
    """Agent-made ideas (scout proposals, lead follow-ups) — the lead may park them."""
    d = task.get("details") or ""
    return SCOUT_MARK in d or FOLLOW_MARK in d


def _complexity_fields(r: dict) -> dict:
    """The lead's complexity estimate for POST /propose, only when given."""
    if not r.get("complexity"):
        return {}
    return {"complexity": r["complexity"], "complexity_reason": r.get("complexity_reason") or ""}


def _texts(value: Any) -> list[str]:
    """A list of short texts; a bare string is one of them, not its letters."""
    rows = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return [str(x).strip() for x in rows if str(x).strip()]


def _claims(rows: Any) -> list[dict]:
    """The usable {point, task} pairs: this open point is that task's work."""
    return [{"point": " ".join(r["point"].split())[:2000], "task": r["task"]} for r in (rows if isinstance(rows, list) else [])
            if isinstance(r, dict) and isinstance(r.get("point"), str) and r["point"].strip()
            and type(r.get("task")) is int]


def _proofs(rows: Any) -> list[dict]:
    """The usable {point, proof} pairs: this open point is settled by now."""
    return [{"point": " ".join(r["point"].split())[:2000], "proof": r["proof"].strip()[:1000]}
            for r in (rows if isinstance(rows, list) else [])
            if isinstance(r, dict) and all(isinstance(r.get(k), str) and r[k].strip() for k in ("point", "proof"))]


def nomination(c: Optional[dict], made: Iterable[dict] = ()) -> Optional[dict]:
    """What POST /autoclose needs, or None when the entry leaves something to
    the user: a decision, or a point that is neither settled nor has a task that takes care of it.
    ``made``: {point, task} of the follow-ups just created for it. A missing
    or malformed field is not a "no"."""
    if not c or c.get("discuss") is not False or c.get("decision") != []:
        return None
    lists = {k: c.get(k) for k in ("open", "check_later", "leftover")}
    if any(not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v) for v in lists.values()):
        return None
    covered = [*_claims(c.get("covered")), *made]
    settled = _proofs(c.get("settled"))
    known = {x["point"] for x in [*covered, *settled]}
    if any(" ".join(x.split()) not in known for v in lists.values() for x in v):
        return None
    later = lists["check_later"]
    left = [*lists["leftover"], *(x for x in lists["open"] if x not in lists["leftover"] and x not in later)]
    did, why = c.get("did"), c.get("why")
    if not (isinstance(did, str) and did.strip() and isinstance(why, str) and why.strip()):
        return None
    return {"did": did.strip()[:1000], "why": why.strip()[:1000], "covered": covered,
            **({"settled": settled} if settled else {}),
            "open": {"decision": [], "check_later": later, "leftover": left}}


def parse_lead(text: str) -> Optional[dict]:
    """The last ``# Lead`` block -> {recommend: [{id, note}], park: [{id, reason}],
    summary}, or None when there is none (the run is then not counted)."""
    blocks = LEAD_RE.findall(text or "")
    if not blocks:
        return None
    try:
        raw = json.loads(blocks[-1])
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None

    def rows(key: str, field: str) -> list[dict]:
        out = []
        for r in raw.get(key) or []:
            if isinstance(r, dict) and isinstance(r.get("id"), int) and str(r.get(field) or "").strip():
                out.append({"id": r["id"], field: str(r[field]).strip()})
        return out

    create = []
    for c in raw.get("create") or []:
        if isinstance(c, dict) and str(c.get("title") or "").strip() and isinstance(c.get("from"), int):
            prio = c.get("prio")
            create.append({"title": str(c["title"]).strip()[:200], "details": str(c.get("details") or "").strip(),
                           "prio": prio if prio in (1, 2, 3) else 2, "from": c["from"],
                           "covers": _texts(c.get("covers")), "note": str(c.get("note") or "").strip(),
                           "complexity": str(c.get("complexity") or "").strip(),
                           "complexity_reason": str(c.get("complexity_reason") or "").strip(),
                           "auto": c.get("auto") if isinstance(c.get("auto"), dict) else None,
                           "repos": [str(x) for x in (c.get("repos") or []) if isinstance(x, str)],
                           **scouts.cause(c)})
    park = []
    for r_ in raw.get("park") or []:
        if isinstance(r_, dict) and isinstance(r_.get("id"), int) and str(r_.get("reason") or "").strip():
            park.append({"id": r_["id"], "reason": str(r_["reason"]).strip(),
                         "into": r_["into"] if isinstance(r_.get("into"), int) else None,
                         "done": bool(r_.get("done")), "close": bool(r_.get("close"))})
    watchdog = []
    for w in raw.get("watchdog") or []:
        if not isinstance(w, dict) or w.get("action") not in ("fix", "dismiss") or not str(w.get("reason") or "").strip():
            continue
        alerts = [a for a in (w.get("alerts") or []) if isinstance(a, int)]
        if not alerts:
            continue
        task = w.get("task") if isinstance(w.get("task"), dict) else {}
        if w["action"] == "fix" and not str(task.get("title") or "").strip():
            continue
        watchdog.append({"action": w["action"], "alerts": alerts, "reason": str(w["reason"]).strip(),
                         "group": str(w.get("group") or "").strip()[:120],
                         "task": {"title": str(task.get("title") or "").strip()[:200],
                                  "details": str(task.get("details") or "").strip(),
                                  "prio": task.get("prio") if task.get("prio") in (1, 2, 3) else 2,
                                  "repos": [str(x) for x in (task.get("repos") or []) if isinstance(x, str)],
                                  "complexity": str(task.get("complexity") or "").strip(),
                                  **scouts.cause(task)}})
    recommend = rows("recommend", "note")
    for r, src in zip(recommend, [r_ for r_ in raw.get("recommend") or []
                                  if isinstance(r_, dict) and isinstance(r_.get("id"), int)
                                  and str(r_.get("note") or "").strip()]):
        r["complexity"] = str(src.get("complexity") or "").strip()
        r["complexity_reason"] = str(src.get("complexity_reason") or "").strip()
        r["auto"] = src.get("auto") if isinstance(src.get("auto"), dict) else None
        r["auto_why"] = str(src.get("auto_why") or "").strip()[:500]
        r["update"] = str(src.get("update") or "").strip()[:3000]
    closeout = []
    for c in raw.get("closeout") or []:
        if isinstance(c, dict) and isinstance(c.get("id"), int) and str(c.get("note") or "").strip():
            points = _texts(c.get("open"))
            points += [x for k in ("decision", "check_later", "leftover") for x in _texts(c.get(k)) if x not in points]
            if len(points) > 6:
                points = [*points[:6], f"… und {len(points) - 6} weitere, siehe Task"]
            closeout.append({"id": c["id"], "note": str(c["note"]).strip(), "open": points,
                             "discuss": bool(c.get("discuss")), "raw": c})
    waiting = [{"id": c["id"], "note": str(c["note"]).strip(), "answer": c.get("answer")} for c in raw.get("waiting") or []
               if isinstance(c, dict) and isinstance(c.get("id"), int) and str(c.get("note") or "").strip()]
    # Two entries for one task: every point counts, and it is the user's card.
    merged: dict[int, dict] = {}
    for c in closeout:
        if first := merged.get(c["id"]):
            first["open"] += [x for x in c["open"] if x not in first["open"]]
            first.update(discuss=first["discuss"] or c["discuss"], raw=None)
        else:
            merged[c["id"]] = c
    closeout = list(merged.values())
    return {"recommend": recommend, "park": park, "create": create, "watchdog": watchdog,
            "closeout": closeout, "waiting": waiting, "summary": str(raw.get("summary") or "").strip()}


def nominate(api_base: str, t: dict, r: dict) -> tuple[str, list[str]]:
    """Nominate an idea for a start without the user's tap: ("started" |
    "limit" (no room right now) | "refused" | "error", why not)."""
    if not r.get("auto") or r["auto"].get("later") is not False:   # an older web app does not ask for "later"
        return "refused", ["er ist erst später dran"] if r.get("auto") else []
    try:
        out = _post(api_base, f"/api/tasks/{t['id']}/autostart",
                    {"note": r["note"], **_complexity_fields(r), "updated_at": t.get("updated_at") or "",
                     **{k: r["auto"].get(k) for k in ("touches", "same_topic", "question", "later")}})
        return ("started", []) if (out or {}).get("result") == "started" else ("error", [])
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("detail")
        except (ValueError, AttributeError):
            detail = None
        if e.code == 409 and isinstance(detail, dict) and detail.get("refused"):
            why = [str(x) for x in detail["refused"]]
            log.info("[lead] #%s not started by itself: %s", t["id"], "; ".join(why))
            return "limit" if detail.get("limit") else "refused", why
        return "error", [str(detail or f"HTTP {e.code}")]
    except Exception as e:  # noqa: BLE001
        log.info("[lead] #%s not started by itself: %s", t["id"], e)
        return "error", [str(e)]


def _starts_itself(api_base: str) -> bool:
    """Is the switch on? Else a card need not say why the user has to tap."""
    try:
        return bool(_get(api_base, "/api/tasks/startable", timeout=8).get("on"))
    except Exception:  # noqa: BLE001 — also an older web app
        return False


def autostart(api_base: str, t: dict, r: dict) -> bool:
    return nominate(api_base, t, r)[0] == "started"


def startable(create: list[dict], closeouts: list[tuple[dict, dict]]) -> list[tuple[dict, dict]]:
    """The follow-ups just made that may be nominated for a start: (task, row),
    at most one per finished task (they cannot name each other as the same
    topic). Not when the finished task still needs the user or is not merged
    (the new branch would lack its work), and never for a later check: each
    point taken over must be one of the task's points that are due now."""
    def points(value: Any) -> set[str]:
        return {" ".join(x.split()) for x in _texts(value)}

    due: dict[int, set[str]] = {}
    for t, r in closeouts:
        raw = r.get("raw") or {}
        if not t.get("unmerged") and raw.get("discuss") is False and raw.get("decision") == [] \
                and isinstance(raw.get("check_later"), list):
            due[t["id"]] = (points(raw.get("open")) | points(raw.get("leftover"))) - points(raw["check_later"])
    out = []
    for c in create:
        covers = points(c["covers"])
        if c.get("task") and c["auto"] and c["note"] and covers and covers <= due.get(c["from"], set()):
            out.append((c["task"], c))
            del due[c["from"]]
    return out


def _waiting_key(t: dict) -> str:
    return f"{t['id']}:{t.get('updated_at') or ''}"


def _closeout_line(t: dict) -> str:
    out = [f"- #{t['id']} {t['title']}" + (" [branch not merged yet]" if t.get("unmerged") else ""),
           # Uncut: what is still open is its last section.
           "  " + " ".join(str(t.get("summary") or t.get("last_stage") or "").split())[:4000]]
    if t.get("still_open"):
        out.append("  task chat says open: " + json.dumps(
            {k: v for k, v in t["still_open"].items() if k != "at"}, ensure_ascii=False))
    if t.get("follow_ups"):
        out.append("  follow-up tasks: " + "; ".join(
            f"#{f['id']} [{f['status']}] {f['title']}" for f in t["follow_ups"]))
    for f in t.get("open_findings") or []:
        out.append(f"  open {f.get('severity')} ({f.get('role')}, point \"{f.get('label') or f.get('id')}\"): " + " ".join(str(f.get("text") or "").split())[:400])
    return "\n".join(out)


def _waiting_line(t: dict) -> str:
    return (f"- #{t['id']} {t['title']}\n  waits for: {t.get('waits_for') or '?'}\n  so far: "
            + " ".join(str(t.get("last_stage") or t.get("summary") or "").split())[:800]
            + ("\n  questions in full: " + " ".join(t["questions"].split())
               if (t.get("questions") or "") not in (t.get("waits_for") or "") else "")
            + ("\n  the user's buttons: " + json.dumps(t["choices"], ensure_ascii=False) if t.get("choices") else ""))


def waiting_card(t: dict, r: dict, autopilot: str = "") -> dict:
    """The card for a task that stopped and needs the user: what is missing,
    and the way into its chat (nothing is decided on the card itself)."""
    return {"title": f"Wartet auf dich: #{t['id']} {t['title']}"[:200], "source": "lead",
            "text": r["note"] + (f"\n\n{autopilot}" if autopilot else ""),
            "buttons": [[{"label": "Zum Task – dort klären", "data": f"goto:{t['id']}"}]]}


# "… (angelegt)" in an open point is the agent's claim, not a fact — the card
# says itself which follow-ups exist (user 2026-12-19: one said "angelegt",
# but the create had been cut off).
_CLAIM_RE = re.compile(r"\s*[(\[–-]?\s*(?:wird |ist |bereits |schon )?(?:als Folge-?\w* )?angelegt\b[^)\]]*[)\]]?\s*$", re.I)


def closeout_card(t: dict, r: dict, follow_ups: list[dict], missing: Iterable[str] = (),
                  autopilot: str = "") -> dict:
    """The card for one done task: close it (archive its chat), or what is
    still open with the way into the task chat. ``follow_ups``: idea tasks
    that exist for it (made now or earlier); ``missing``: follow-ups the lead
    wanted that could not be created; ``autopilot``: what it made of the task."""
    tid = t["id"]
    finish = {"label": "Abschließen – Chat archivieren", "data": f"finish:{tid}"}
    goto = {"label": "Zum Task – dort klären", "data": f"goto:{tid}"}
    lines = [r["note"]]
    if r["open"]:
        lines.append("Noch offen:\n" + "\n".join(f"· {_CLAIM_RE.sub('', x) or x}" for x in r["open"]))
    if follow_ups:
        lines.append("Folge-Idee" + ("n" if len(follow_ups) > 1 else "") + " vorhanden: "
                     + ", ".join(f"#{f['id']} {f['title']}" for f in follow_ups))
    missing = [m for m in missing if m]
    if missing:
        lines.append("Nicht angelegt (bitte im Task klären): " + "; ".join(missing))
    if autopilot:
        lines.append(autopilot)
    if r["discuss"]:
        rows = [[goto], [{**finish, "label": "Trotzdem abschließen – Chat archivieren"}]]
    elif r["open"]:
        rows = [[finish], [goto]]
    else:
        rows = [[finish]]
    return {"title": f"{'Noch offen' if r['open'] or r['discuss'] else 'Abschließen'}: #{tid} {t['title']}"[:200],
            "text": "\n\n".join(lines), "source": "lead", "buttons": rows}


def _origin(t: dict) -> str:
    who = "Scout" if from_scout(t) else "User"
    return f"{who}, aus Nutzer-Feedback: startet nur der User" if t.get("origin") == "outside" else who


def _line(t: dict, with_details: bool = False) -> str:
    origin = _origin(t)
    head = f"- #{t['id']} [{t['status']}, prio {t['prio']}, {origin}] {t['title']}"
    if t.get("proposed_at"):
        head += " — schon vorgeschlagen, wartet auf Freigabe"
    if not with_details:
        return head
    body = " ".join(((t.get("refined_spec") or t.get("details") or "").split()))[:700]
    return f"{head}\n  {body}" if body else head


def _backlog_line(t: dict) -> str:
    origin = _origin(t)
    body = " ".join(((t.get("lead_note") or t.get("details") or "").split()))[:200]
    head = f"- #{t['id']} [prio {t['prio']}, {origin}] {t['title']}"
    return f"{head}\n  {body}" if body else head


def _alert_line(a: dict) -> str:
    text = " ".join(str(a.get("text") or "").split())[:300]
    mark = " (Prüf-Chat offen)" if a.get("checked") else ""
    return f"- [{a['id']}] {str(a.get('ts') or '')[:16]} {a.get('title') or ''}{mark}\n  {text}"


# For the finished and the stopped tasks, in the daily run and in the small one.
SITTING_RULES = """Done tasks not closed yet: go through every one above. The user closes a
task by archiving its chat; you prepare that decision. Check read-only what
the task left behind (its summary and open findings above, the code, whether
it is merged / deployed / live where that was the point, questions nobody
answered) and write one "closeout" entry per task:
- nothing important open: "note" = one German sentence on what was achieved;
  "open" stays empty. The user gets a card with one tap to close it.
- something important is open (a follow-up task is needed, a step only the
  user can do, an unanswered question, not live yet): list each point in
  "open" (short German phrases the user understands without the task).
{follow} Never write "angelegt" into "open": the card shows which
  follow-up ideas really exist. Cosmetic or low-severity
  leftovers are not "open" — mention them in the note at most.
- Every entry also carries three lists, always all of them ([] = you checked,
  nothing there), and "discuss" as true or false:
  "decision": a real choice only the user can make, where a different answer
  would change something (money, risk, taste, deleting data, a go-ahead for
  something live, two ways with different results); not a nod to what checked
  facts already settle, that goes into "why"; in doubt it is a decision;
  "check_later": only what nobody would notice by itself and what would do
  harm if it went wrong (money, wrong or lost data that stays, security) or must be done on a date;
  not "see whether the next run works" when an alert or a failed run would
  show it (check that; if you cannot tell, name it) or the user would see it
  in normal use without loss;
  "leftover": known remaining errors or work without a task, also useful
  extras "only if wanted" (the user decides when starting them).
  Fill them honestly: a task may be closed without asking the user when
  "decision" is empty and every other point has a task that takes care of it;
  everything else is their card. Whatever the summary asks
  somebody to do, watch, try or decide belongs in one, also when it is called
  small, optional or unrelated. Leave out what nobody has to act on: review
  notes without effect on data or behaviour, limits and edge cases the review
  accepted, how a rare fault is handled when that was tested with a simulated
  one, watching in general without an event or date, backups kept for a way
  back. When in doubt, name the point. The task chat's own lists are above; do not drop
  one of its points unless you verified that it is settled.
- "did" (one or two plain German sentences: what the task did) and "why" (one
  sentence: why it can be closed, with what you checked) — the user reads them
  as the record when the task is closed that way.
- "discuss": true when it is too tangled for a card (several linked
  decisions, unclear state): the card then leads into the task chat first.

Stopped tasks waiting for the user: write one "waiting" entry per task
above. "note" = two or three German sentences the user understands without
opening the task: what is done so far, what exactly is missing from them
(which go-ahead, which answer, which decision) and, if you have one, what
you would do. You decide nothing here and start nothing; the card only
leads the user into the task chat.
Where a task lists "the user's buttons", also predict their answer: "answer"
= {{"data": the button's data copied exactly, "text": for "own" and
"replannote" the German text you would send, else "", "why": one plain German
sentence with what you checked, "touches": every one that the step or what
follows directly from it touches, out of "money" (real money), "live_data"
(writes to live data), "delete", "legal" (legal texts, claims, advertising),
"source" (a new data source or other fetching), "privacy" (personal data),
"rollout", "credentials", "publish" (anything leaves this server); [] = you
checked, none}}. This is a trial: nothing is carried out,
the prediction is only compared with what the user then does. Predict only
what is clear from facts you verified now (a cause outside the task that is
gone, one option that the code, the task or an earlier decision of the user
already settles). "answer": null when it is a matter of taste, cost, priority
or risk, or when you are not sure; a wrong prediction is worse than none."""

FOLLOW = """  Work or a later check that somebody should really do needs a task, so that
  this one can be closed. This holds for every point in "open", "check_later"
  and "leftover", for the points in the task chat's own lists, and for open
  medium findings (their point is the quoted label above):
  - No task has it yet: "create" a follow-up idea ("from": this task) with
    "covers": the points it takes over, copied word for word. One idea for
    points that belong together, not one per point; for a later check put the
    date or event and what to look at into its details. You start nothing;
    without the user's approval only the app may, where "auto" allows it.
  - A task that is not finished yet has it already (read it first): add {"point": word for word,
    "task": number} to this entry's "covered".
  - You verified now that it is settled since (rolled out in the meantime, the
    number was right after all, the run it waited for went well): add {"point": word for word,
    "proof": one German sentence with what you looked at and saw} to this entry's
    "settled", and leave it out of your own lists. Not for "probably", and not
    for a look whose date or event is still to come.
  Never do this with a decision, a go-ahead, or a step only the user can do:
  that belongs in "decision". Do not invent work to get a task closed, and do
  not cover a point with a task that is merely about something similar.
  """ + scouts.CAUSED_BY

# tasks/red_lines.py: the app only has a few words as a net under this answer.
TOUCHES_NOTE = """What "touches" may name, for the work itself and for what it does once it is
rolled out:
  - "money": a strategy, bot or account that trades or pays with real money: switching it
    on or off, its code, limits, amounts, or data it trades on (paper and demo are not)
  - "costs": new or higher spending: a subscription, a paid plan, API or data source, a
    purchase, a new account, a higher paid limit, a dearer model, a bulk run on a paid API
    (not the unchanged use of an API the project already calls)
  - "security": access to our own apps, accounts and servers: login, sessions, access rules,
    rate limits, firewall, ports, networks, tunnels, secrets, anything newly reachable from
    outside, also when it closes a gap (not how a scraper talks to someone else's site)
  - "delete": something that is there today and cannot be restored: user data, backups,
    volumes, history (not wrong rows that a job writes again or that are saved first)
  - "erase": the code by which the app later deletes users' data for good: a deleted account
    or receipt, a period that is over, a clean-up job. With what is there today: also "delete"
  - "live_data": existing live data corrected by hand, script or migration
  - "legal": what can bring the owner into legal trouble: a text with legal meaning
    (privacy policy, imprint, terms, notices, consent), advertising or income, a claim
    about health, organic origin or "the cheapest", someone else's logos, pictures, texts
  - "source": a site, page, interface or feed the project does not fetch from today, one
    that is switched off, fetching more often, faster or more, a way around a block, a
    login or a robots rule (not: reading better what is already fetched)
  - "privacy": new personal data, a new use of it, keeping it longer, a new recipient, new
    storage on the visitor's device
  - "publish": something leaves this server for others (not the release's own git push)
  For all of them except "live_data" and "erase": in doubt name it, these are the user's.
  A price or product that is wrong in the app, or read wrongly, is none of them. Wrong or missing data
  that users see now is clearly needed work: put it first."""

AUTO = """"auto": null, or — only when it is clearly
needed: a real problem you verified again just now, one obvious way to solve
it, nothing for the user to weigh — {"touches": every one the work touches, see
below ([] = you checked, none), "same_topic": ids of tasks under way on the same topic ([] = you
checked, none), "question": true when the user must answer something first, else
false, "later": true when it only makes sense after a date or event still to
come (a next run, a release, a first use), else false; a date that only says
since when prices are wrong is no reason to wait}. The app may then start
it without the user's tap. New features, matters of
taste or priority: null. A high effort or work on several places is no reason
for null: the app itself knows which effort it may start. With null also give
"auto_why": one short German sentence with the reason. """ + TOUCHES_NOTE

STILL_TRUE = """Only report what is still true NOW: the watchdog report and logs cover a past
window — before you mention a finding, check the current logs / state and the
memory notes (a note may say it was fixed). Drop what is resolved."""


def build_prompt(scout: dict, label: str, ideas: list[dict], active: list[dict], ledger: str,
                 budget: dict, assignment: str, persona: str, finished: Optional[list[dict]] = None,
                 decided: str = "", alerts: Optional[list[dict]] = None,
                 backlog: Optional[list[dict]] = None, closeout: Optional[list[dict]] = None,
                 stopped: Optional[list[dict]] = None) -> str:
    limit = int(scout.get("max_proposals") or 3)
    waiting = sum(1 for t in ideas if t.get("proposed_at"))
    return f"""You are the team lead for {label}. You run unattended once a day;
your output goes to the user's lead channel. Investigate read-only (no file
edits, no git mutations, no deploys, never print secrets) — read code, logs
and the tasks below as needed.

{untrusted.NOTE}

{persona}

{assignment}

## Ideas (new / refined) — your backlog
{untrusted.block(chr(10).join(_line(t, True) for t in ideas))}

## Backlog — parked earlier "for later" (ids in the same space)
{untrusted.block(chr(10).join(_backlog_line(t) for t in (backlog or [])))}

## Running pipelines
{untrusted.block(chr(10).join(_line(t) for t in active))}

## Just finished — follow-ups they name (each shown to you once)
{untrusted.block(chr(10).join(f"- #{t['id']} {t['title']}{chr(10)}  " + " ".join((t.get("execute_summary") or "").split())[:1500] for t in (finished or [])))}

## Done, not closed by the user yet (shown again only when something changed)
{untrusted.block(chr(10).join(_closeout_line(t) for t in (closeout or [])))}

## Stopped, waiting for the user (each shown to you once per stop)
{untrusted.block(chr(10).join(_waiting_line(t) for t in (stopped or [])))}

## Recent results
{untrusted.block(ledger)}

## Open watchdog alerts (not yet handled by you; ids in [brackets])
{untrusted.block(chr(10).join(_alert_line(a) for a in (alerts or [])))}

## Weekly budget (pacer)
{json.dumps(budget, ensure_ascii=False)}
{decided}
## Output contract
Recommend at most {limit} new task(s) to start ({waiting} earlier recommendation(s)
still wait for the user's click — do not repeat them) — the ones with the best
value for the budget left; zero is fine. When the ideas do not fill these
slots with worthwhile work, take the next best tasks from the Backlog
(re-check that they still make sense against the current code) — the
backlog is "later", and later has come once the ideas are used up. Backlog
entries that are obsolete or already done may go into "park" with
"close": true or "done": true (other park outcomes do not apply to them). For each, a German note for the phone: why now, rough plan,
risk, effort — and a complexity estimate ("complexity": "low" | "medium" |
"high", "complexity_reason": one short German sentence). It picks the
models: low = Sonnet for heavy roles, Haiku for light ones; medium = Opus
only for heavy roles (e.g. architect, data, audit); high = Opus almost
everywhere. Estimate honestly from the work, not the topic: a config
change, small fix or clearly scoped feature is low; new logic across a few
files, or a backtest with known tooling, is medium; new models/strategies,
data pipelines with subtle correctness risk, architecture or anything
touching production, live systems or money is high. When unsure, take the higher level.
Each recommendation also carries {AUTO}
For the just-finished tasks: create an idea for each follow-up
they explicitly name (a "Folgetask", an open point the review left, an
inventory of remaining work) unless it already exists as an idea — check
the repo for the details (e.g. an inventory file the task wrote). Tidy the ideas: every entry in "park" needs a
reason and exactly one outcome —
- "into": <id>  same topic as another task: merged there (content appended), closed;
- "done": true  the work already exists: checked off as done;
- "close": true will not be done (duplicate without a target, obsolete,
  no longer wanted): closed, kept for reference;
- none of these: still worth doing, but LATER — parked in the backlog.
Backlog means "do it later", so never park what is obsolete — close it.
Agent-made ideas (Scout / Folge-Task) are handled right away; for the user's
own tasks each entry becomes a card where the user taps the action /
Löschen / Behalten — so list them there, not only in the summary.

Watchdog alerts: go through every one above. Group repeats (same check,
same cause). For each group investigate read-only — current logs, state,
code, memory notes — and decide:
- "fix": a real problem that needs a change: describe the fix as a task
  (problem with evidence, scope, how to verify); it gets a start card. If an
  idea or running task already covers it, say so in the reason and use
  "dismiss" instead.
- "dismiss": noise, expected behaviour, transient, or already fixed — the
  user gets a card to delete these alerts; the reason must say why (with the
  evidence you checked).
Every listed alert id belongs to exactly one group. {scouts.CAUSED_BY}

{SITTING_RULES.format(follow=FOLLOW)}

{STILL_TRUE}
End with exactly this block, nothing after it:

# Lead
```json
{{"recommend": [{{"id": 12, "note": "...", "complexity": "medium", "complexity_reason": "...", "auto": {{"touches": [], "same_topic": [], "question": false, "later": false}}}}, {{"id": 13, "note": "...", "complexity": "low", "complexity_reason": "...", "auto": null, "auto_why": "Neue Funktion, das ist Geschmackssache."}}], "park": [{{"id": 3, "reason": "...", "into": 7}}, {{"id": 4, "reason": "...", "done": true}}, {{"id": 5, "reason": "...", "close": true}}, {{"id": 6, "reason": "..."}}], "create": [{{"from": 109, "title": "...", "details": "problem, scope, how to verify", "prio": 2, "repos": ["..."], "covers": ["ersten Lauf am Dienstag ansehen"]}}], "waiting": [{{"id": 8, "note": "...", "answer": {{"data": "opt:8:2:1:0", "text": "", "why": "...", "touches": []}}}}, {{"id": 9, "note": "...", "answer": null}}], "closeout": [{{"id": 21, "note": "...", "did": "...", "why": "...", "open": [], "decision": [], "check_later": [], "leftover": [], "discuss": false}}, {{"id": 22, "note": "...", "did": "...", "why": "...", "open": ["Monitoring auf dem Host neu starten"], "decision": [], "check_later": ["ersten Lauf am Dienstag ansehen"], "leftover": [], "covered": [{{"point": "...", "task": 12}}], "settled": [{{"point": "...", "proof": "..."}}], "discuss": false}}], "watchdog": [{{"group": "kurzer Name", "alerts": [101, 102], "action": "dismiss", "reason": "..."}}, {{"group": "...", "alerts": [103], "action": "fix", "reason": "...", "task": {{"title": "...", "details": "...", "prio": 1, "repos": ["..."]}}}}], "summary": "2-4 Sätze auf Deutsch: Lage, was du empfiehlst, was du aufgeräumt / neu angelegt hast"}}
```
"""


def _get(api_base: str, path: str, timeout: float = 30) -> Any:
    with urllib.request.urlopen(f"{api_base}{path}", timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def _patch(api_base: str, path: str, body: dict) -> Any:
    return _post(api_base, path, body, "PATCH")


def _post(api_base: str, path: str, body: dict, method: str = "POST") -> Any:
    req = urllib.request.Request(f"{api_base}{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"null")


def autoclose(api_base: str, task_id: int, body: dict) -> tuple[str, list[str]]:
    """Nominate a finished task: ("closed" | "would_close" | "refused" |
    "error", why not). The web app decides; any failure leaves it to the user."""
    try:
        return str(_post(api_base, f"/api/tasks/{task_id}/autoclose", body).get("result")), []
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("detail")
        except (ValueError, AttributeError):
            detail = None
        if e.code == 409 and isinstance(detail, dict) and detail.get("refused"):
            return "refused", [str(x) for x in detail["refused"]]
        return "error", [str(detail or f"HTTP {e.code}")]
    except Exception as e:  # noqa: BLE001 — the card must go out whatever happened
        return "error", [str(e)]


def autopilot_line(result: str, reasons: list[str], auto: dict) -> str:
    if result == "would_close":
        return f"Autopilot hätte abgeschlossen, weil: {auto['why']}"
    if result == "refused":
        return "Autopilot lässt die Karte dir, weil: " + "; ".join(reasons)
    return "Autopilot konnte nicht prüfen: " + "; ".join(reasons)


def _budget(api_base: str) -> dict:
    try:
        with urllib.request.urlopen(f"{api_base}/api/budget", timeout=10) as r:
            return json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


class Sitting:
    """The tasks that sit with the user (GET /api/tasks/closeout) and which of
    them the lead has carded already, remembered in the lead's state."""

    def __init__(self, control: Path, sid: str, state: dict):
        self.control, self.sid, self.state = control, sid, state
        self.done: list[dict] = []
        self.waiting: list[dict] = []
        # Task id -> state it was last carded in: one that changed since comes again.
        self.seen_done = dict(state.get("closeout_keys") or {})
        self.seen_waiting = set(state.get("waiting_seen") or [])

    def load(self, rows: list[dict]) -> None:
        done_rows = [t for t in rows if t.get("state", "done") == "done"]
        # Ids carded before the keys existed: their state now is the one shown.
        # A web app without keys yet: go by the ids until it has them.
        old = set(self.state.get("closeout_seen") or [])
        if old and all(t.get("key") for t in done_rows):
            for t in done_rows:
                if t["id"] in old:
                    self.seen_done.setdefault(str(t["id"]), t["key"])
            self.state["closeout_keys"], old = self.seen_done, set()
            self.state.pop("closeout_seen")
        self.done = [t for t in done_rows if t["id"] not in old
                     and self.seen_done.get(str(t["id"])) != str(t.get("key"))][:CLOSEOUT_MAX]
        # Keyed by the stop (id + last change): a task that moves on and stops again comes again.
        self.waiting = [t for t in rows if t.get("state") == "waiting"
                        and _waiting_key(t) not in self.seen_waiting][:CLOSEOUT_MAX]

    def answered(self, out: dict) -> tuple[list, list]:
        """The lead's entries with their tasks: (closeouts, waitings)."""
        done, waiting = {t["id"]: t for t in self.done}, {t["id"]: t for t in self.waiting}
        return ([(done[r["id"]], r) for r in out["closeout"] if r["id"] in done],
                [(waiting[r["id"]], r) for r in out["waiting"] if r["id"] in waiting])

    def carded(self, t: dict) -> None:
        """Ticked off only once its card is out: one the lead skipped or whose
        card failed comes again."""
        if t.get("state") == "waiting":
            self.seen_waiting.add(_waiting_key(t))
            self.state["waiting_seen"] = sorted(self.seen_waiting)[-1000:]
        elif not t.get("key"):
            self.state["closeout_seen"] = sorted({*(self.state.get("closeout_seen") or []), t["id"]})[-1000:]
        else:
            self.seen_done.pop(str(t["id"]), None)
            self.seen_done[str(t["id"])] = str(t.get("key"))
            self.state["closeout_keys"] = dict(list(self.seen_done.items())[-1000:])
        scouts.save_state(self.control, self.sid, self.state)


async def _create_follow_ups(sid: str, rows: list[dict], most: int) -> tuple[list[dict], dict, dict]:
    """(created tasks, also as ``task`` in their row; from-task -> titles that were cut off or failed,
    from-task -> the {point, task} pairs the new ones take over)."""
    created: list[dict] = []
    not_created: dict[int, list[str]] = {}
    made: dict[int, list[dict]] = {}
    for i, c in enumerate(rows):
        if i >= most:
            not_created.setdefault(c["from"], []).append(c["title"])
            continue
        try:
            t = await asyncio.to_thread(tasks_api.create_task, c["title"],
                                        f"{c['details']}\n\n{FOLLOW_MARK}{c['from']}, angelegt vom Lead)",
                                        c["prio"], c["repos"], from_task=c["from"], **scouts.cause(c))
            created.append(t)
            c["task"] = t
            made.setdefault(c["from"], []).extend(_claims([{"point": p, "task": t["id"]} for p in c["covers"]]))
        except Exception as e:  # noqa: BLE001
            log.warning("[lead %s] create follow-up failed: %s", sid, e)
            detail = getattr(e, "detail", None)
            like = (detail.get("similar") or [{}])[0].get("id") if isinstance(detail, dict) else None
            not_created.setdefault(c["from"], []).append(c["title"] + (f" (sehr ähnlich: #{like})" if like else ""))
    return created, not_created, made


async def _post_closeouts(api_base: str, channel: str, sitting: Sitting, closeouts: list,
                          created: Iterable[dict] = (), not_created: Optional[dict] = None,
                          made: Optional[dict] = None) -> list[dict]:
    """Nominate or card every finished task; returns those the autopilot closed."""
    auto_closed = []
    for t, r in closeouts:
        missing, said = (not_created or {}).get(t["id"], []), ""
        auto = nomination(r["raw"], (made or {}).get(t["id"], ()))
        if auto and not missing and len(auto_closed) < AUTOCLOSE_MAX:
            result, reasons = await asyncio.to_thread(autoclose, api_base, t["id"], auto)
            if result == "closed":   # its record is the card
                auto_closed.append(t)
                sitting.carded(t)
                continue
            said = autopilot_line(result, reasons, auto)
        # Every follow-up idea of this task, made now or in an earlier run.
        mark = f"{FOLLOW_MARK}{t['id']},"
        follow = [*(t.get("follow_ups") or []), *(x for x in created if mark in (x.get("details") or ""))]
        follow = list({x["id"]: x for x in follow}.values())
        try:
            await asyncio.to_thread(_post, api_base, f"/api/notify/{channel}",
                                    closeout_card(t, r, follow, missing, said))
            sitting.carded(t)
        except Exception as e:  # noqa: BLE001
            log.warning("[lead %s] closeout card #%s failed: %s", sitting.sid, t["id"], e)
    return auto_closed


def would_answer(api_base: str, t: dict, answer: Any) -> str:
    """Trial: hand in the lead's prediction, back comes the line for the card
    ("" when there is none or anything is wrong with it)."""
    if not t.get("choices"):
        return ""
    if not isinstance(answer, dict):
        answer = {"data": "", "touches": []}     # none: takes an earlier one back
    body = {k: answer.get(k) for k in ("data", "touches")}
    body.update(why=str(answer.get("why") or "")[:1000], text=str(answer.get("text") or "")[:2000], updated_at=t.get("updated_at"))
    try:
        return str(_post(api_base, f"/api/tasks/{t['id']}/would_answer", body).get("line") or "")
    except Exception as e:  # noqa: BLE001 — only the trial misses a case, the card goes out
        log.info("[lead] prediction for #%s not taken: %s", t["id"], e)
        return ""


async def _post_waitings(api_base: str, channel: str, sitting: Sitting, waitings: list) -> None:
    for t, r in waitings:
        try:
            line = await asyncio.to_thread(would_answer, api_base, t, r.get("answer"))
            if t.get("not_released"):
                line = "\n\n".join(x for x in (f"Der Autopilot rollt das nicht selbst aus, weil: {t['not_released']}.", line) if x)
            await asyncio.to_thread(_post, api_base, f"/api/notify/{channel}", waiting_card(t, r, line))
            sitting.carded(t)
        except Exception as e:  # noqa: BLE001
            log.warning("[lead %s] waiting card #%s failed: %s", sitting.sid, t["id"], e)


# ---- the small run: a task just finished or stopped ------------------------------

_event_checked: dict[str, float] = {}   # lead id -> when the web app was last asked


def _event_key(t: dict) -> str:
    return _waiting_key(t) if t.get("state") == "waiting" else str(t.get("key"))


def fresh(rows: list[dict], tried: dict) -> list[dict]:
    """Quiet long enough, and not tried in this state yet."""
    return [t for t in rows if isinstance(t.get("quiet_s"), (int, float)) and t["quiet_s"] >= EVENT_QUIET_S
            and tried.get(str(t["id"])) != _event_key(t)]


def events(scout: dict, control: Path, state: dict, now: float, api_base: str) -> list[dict]:
    """The tasks a small run should look at now ([] = no run). Several that
    finish within EVENT_GAP_S share one."""
    sid = str(scout["id"])
    if scout.get("events") is False or not scout.get("channel"):
        return []
    if now - max(float(state.get("last_run") or 0), float(state.get("last_events") or 0)) < EVENT_GAP_S \
            or now - _event_checked.get(sid, 0) < EVENT_CHECK_S:
        return []
    _event_checked[sid] = now
    try:
        rows = _get(api_base, "/api/tasks/closeout", timeout=8)
    except Exception as e:  # noqa: BLE001 — asked again soon, and the daily run looks anyway
        log.warning("[lead %s] closeout list unavailable: %s", sid, e)
        return []
    sitting = Sitting(control, sid, dict(state))
    sitting.load(rows)
    return fresh([*sitting.done, *sitting.waiting], state.get("event_keys") or {})


def note_events(state: dict, rows: list[dict], now: float) -> None:
    """Before the run: one state of a task starts one small run, also when it
    fails or the lead skips the task. The daily run catches those."""
    tried = dict(state.get("event_keys") or {})
    for t in rows:
        tried.pop(str(t["id"]), None)
        tried[str(t["id"])] = _event_key(t)
    state.update(event_keys=dict(list(tried.items())[-500:]), last_events=now)


def build_events_prompt(label: str, done: list[dict], waiting: list[dict], assignment: str, persona: str,
                        decided: str = "") -> str:
    return f"""You are the team lead for {label}. This is a small run: the tasks below
just finished or stopped. Look only at them. Recommending and tidying tasks
and the watchdog belong to your daily run; leave them out, also where the
assignment below asks for them. The only tasks you create are follow-ups of
the finished ones below; look at the existing tasks first (GET /api/tasks and
GET /api/tasks?status=backlog, the ideas for later). Investigate read-only (no file
edits, no git mutations, no deploys, never print secrets).

{untrusted.NOTE}

{persona}

{assignment}

## Done, not closed by the user yet
{untrusted.block(chr(10).join(_closeout_line(t) for t in done))}

## Stopped, waiting for the user
{untrusted.block(chr(10).join(_waiting_line(t) for t in waiting))}
{decided}
## Output contract
{SITTING_RULES.format(follow=FOLLOW)}

Every "create" entry also carries {AUTO}
Always null while the finished task still needs a decision, is not merged yet,
or the follow-up takes over a point from "check_later". With "auto" it needs a "note" (two German sentences for the phone: why it is
needed now and what will be done) and "complexity": "low" | "medium" | "high"
with "complexity_reason" (one short German sentence): a small, clearly scoped
fix is low; new logic across a few files is medium; subtle data work,
architecture, production or money is high. When unsure, the higher level.

{STILL_TRUE}
End with exactly this block, nothing after it:

# Lead
```json
{{"waiting": [{{"id": 8, "note": "...", "answer": {{"data": "opt:8:2:1:0", "text": "", "why": "...", "touches": []}}}}, {{"id": 9, "note": "...", "answer": null}}], "closeout": [{{"id": 21, "note": "...", "did": "...", "why": "...", "open": [], "decision": [], "check_later": ["ersten Lauf am Dienstag ansehen"], "leftover": [], "covered": [{{"point": "...", "task": 12}}], "settled": [{{"point": "...", "proof": "..."}}], "discuss": false}}], "create": [{{"from": 21, "title": "...", "details": "problem, scope, how to verify", "prio": 2, "repos": ["..."], "covers": ["ersten Lauf am Dienstag ansehen"], "auto": null}}, {{"from": 21, "title": "...", "details": "...", "prio": 2, "repos": ["..."], "covers": ["..."], "note": "...", "complexity": "low", "complexity_reason": "...", "auto": {{"touches": [], "same_topic": [], "question": false, "later": false}}}}]}}
```
"""


async def run_events(scout: dict, team_dir: Path, control: Path, label: str, cwd: str, api_base: str,
                     ids: Iterable[int]) -> None:
    """Card (or nominate) the tasks that just finished or stopped, and nominate
    clearly needed follow-ups for a start; one the app refuses stays an idea for
    the daily run. No summary message: the cards say it all. ``last_run`` stays the daily run's."""
    sid = str(scout["id"])
    state = scouts.load_state(control, sid)
    sitting = Sitting(control, sid, state)
    sitting.load(await asyncio.to_thread(_get, api_base, "/api/tasks/closeout"))
    ids = set(ids)
    sitting.done = [t for t in sitting.done if t["id"] in ids]
    sitting.waiting = [t for t in sitting.waiting if t["id"] in ids]
    if not sitting.done and not sitting.waiting:
        return
    path = team_dir / "scouts" / f"{sid}.md"
    prompt = build_events_prompt(label, sitting.done, sitting.waiting,
                                 path.read_text(encoding="utf-8").strip() if path.exists() else "",
                                 pipeline.load_role(str(scout.get("role") or "lead")).body,
                                 decisions.prompt_section(control))
    log.info("[lead %s] small run: %s", sid, [t["id"] for t in [*sitting.done, *sitting.waiting]])
    text, _ = await scouts._run_agent(prompt, scout.get("model"), cwd, None)
    (control / "scouts").mkdir(parents=True, exist_ok=True)
    (control / "scouts" / f"{sid}.events.md").write_text(text or "", encoding="utf-8")
    out = parse_lead(text)
    if out is None:
        log.warning("[lead %s] small run: no parseable # Lead block — left to the daily run", sid)
        return
    closeouts, waitings = sitting.answered(out)
    done_ids = {t["id"] for t in sitting.done}
    create = [c for c in out["create"] if c["from"] in done_ids]
    created, not_created, made = await _create_follow_ups(sid, create, EVENT_CREATE_MAX)
    closed = await _post_closeouts(api_base, str(scout["channel"]), sitting, closeouts, created, not_created, made)
    await _post_waitings(api_base, str(scout["channel"]), sitting, waitings)
    # Last: a task is closed on follow-ups that are still ideas, and its card comes first.
    started = [t["id"] for t, c in startable(create, closeouts) if await asyncio.to_thread(autostart, api_base, t, c)]
    log.info("[lead %s] small run done: %d closeouts (%d closed), %d waiting, follow-ups %s, started %s", sid,
             len(closeouts), len(closed), len(waitings), [t["id"] for t in created], started)


def _look(state: dict, t: dict, now: float, answered: bool) -> None:
    looks = state.setdefault("card_looks", {})
    looks.pop(str(t["id"]), None)
    looks[str(t["id"])] = [str(t.get("updated_at")), now, answered]
    state["card_looks"] = dict(list(looks.items())[-200:])


def cards(scout: dict, state: dict, now: float, api_base: str) -> dict:
    """The open start cards to go through now ({} = no run). A card is looked
    at once per state and day; nothing is asked while no start is possible."""
    key = f"{scout['id']}:cards"
    if scout.get("events") is False or not scout.get("channel") or now - _event_checked.get(key, 0) < EVENT_CHECK_S:
        return {}
    _event_checked[key] = now
    try:
        got = _get(api_base, "/api/tasks/startable", timeout=8)
    except Exception as e:  # noqa: BLE001 — also an older web app
        log.info("[lead %s] open cards unavailable: %s", scout["id"], e)
        return {}
    if not got.get("on") or got.get("limits"):
        return {}
    looks = state.get("card_looks") or {}
    # Urgent ideas come along with cards, alone only every EVENT_GAP_S: what turns up meanwhile is bundled.
    bundle = now - max(float(state.get("last_run") or 0), float(state.get("last_ideas") or 0)) >= EVENT_GAP_S
    ideas = [{**t, "idea": True} for t in got.get("ideas") or []]

    def new(t: dict) -> bool:
        seen, at, answered = looks.get(str(t["id"])) or (None, 0, False)
        return seen != str(t.get("updated_at")) or now - at >= (CARD_AGAIN_S if answered else CARD_RETRY_S)
    todo = sorted((t for t in [*(got.get("cards") or []), *ideas] if new(t)), key=lambda t: (t.get("prio") or 2, t["id"]))
    if not todo or (not bundle and all(t.get("idea") for t in todo)):
        return {}
    return {"cards": todo[:CARDS_MAX], "kept": got.get("kept") or []}


def note_cards(state: dict, rows: dict, now: float) -> None:
    """Before the run, so that one that dies is not repeated at once."""
    for t in rows["cards"]:
        _look(state, t, now, False)
    if any(t.get("idea") for t in rows["cards"]):
        state["last_ideas"] = now


def _card_block(t: dict) -> str:
    text = " ".join(str(t.get("refined_spec") or t.get("details") or "").split())[:3000]
    return (f"- #{t['id']} [prio {t.get('prio')}, repos {', '.join(t.get('repos') or [])}, estimate "
            f"{t.get('complexity') or '?'}] {t['title']}\n  {text}\n  "
            + ("New idea of an agent, you have not judged it yet." if t.get("idea") else
               "Your note on the card: " + " ".join(str(t.get("lead_note") or "").split())[:1000]))


def build_cards_prompt(label: str, rows: list[dict], active: list[dict], assignment: str, persona: str,
                       decided: str = "") -> str:
    return f"""You are the team lead for {label}. This is a small run. The cards below
stand in your lead channel with a start button. The user switched the
autopilot on so that you go through them the way they would and start what
should be started; you recommended every one of them yourself. Among them may
be new urgent ideas of agents (marked) that have no card yet: check them as
strictly as in your daily run, prio 1 is only their author's word. Look only at
these entries. Investigate read-only (no file edits, no git mutations, no
deploys, never print secrets).

{untrusted.NOTE}

{persona}

{assignment}

## Open cards
{untrusted.block(chr(10).join(_card_block(t) for t in rows))}

## Running pipelines
{untrusted.block(chr(10).join(_line(t) for t in active))}
{decided}
## Output contract
One "recommend" entry per card, the most useful first (starts are limited).
Check against the current code, logs and data that the problem still exists.
- Start it: "auto" = {{"touches": every one the work touches, see below
  ([] = you checked, none), "same_topic": ids of tasks under way on the same topic
  ([] = you checked, none), "question": true when the user must answer
  something first, else false, "later": true when the work itself only makes
  sense after a date or event still to come, else false. A date that only says
  since when or until when prices are wrong is no reason to wait}}.
  {TOUCHES_NOTE}
  "note" = two German sentences for the phone: why now and what will be done.
- Leave the card: "auto": null, only for a reason: the problem is gone, the
  work exists already, or the user really has to weigh something. A high effort
  is no reason, the app itself knows which effort it may start. "note" = one
  German sentence with that reason.
- Part of the task is done or changed since it was written: "update" = the
  German text added to the task, saying what is done and what remains. The
  planner reads the task, not your note. Otherwise "update": "".
- "complexity": "low" | "medium" | "high" with "complexity_reason" (one short
  German sentence): a small, clearly scoped fix is low; new logic across a few
  files is medium; subtle data work, architecture, production or money is high.

End with exactly this block, nothing after it:

# Lead
```json
{{"recommend": [{{"id": 12, "note": "...", "update": "", "complexity": "medium", "complexity_reason": "...", "auto": {{"touches": [], "same_topic": [], "question": false, "later": false}}}}, {{"id": 13, "note": "...", "update": "", "complexity": "low", "complexity_reason": "...", "auto": null}}]}}
```
"""


async def run_cards(scout: dict, team_dir: Path, control: Path, label: str, cwd: str, api_base: str,
                    rows: dict) -> None:
    """Go through the open start cards as the user would and start what is
    clear. One message says what was started and why the rest was not."""
    sid = str(scout["id"])
    by_id = {t["id"]: t for t in rows["cards"]}
    tasks = await asyncio.to_thread(tasks_api.list_tasks)
    path = team_dir / "scouts" / f"{sid}.md"
    prompt = build_cards_prompt(label, rows["cards"], [t for t in tasks if t["status"] in ACTIVE],
                                path.read_text(encoding="utf-8").strip() if path.exists() else "",
                                pipeline.load_role(str(scout.get("role") or "lead")).body,
                                decisions.prompt_section(control))
    log.info("[lead %s] card run: %s", sid, list(by_id))
    text, _ = await scouts._run_agent(prompt, scout.get("model"), cwd, None)
    (control / "scouts").mkdir(parents=True, exist_ok=True)
    (control / "scouts" / f"{sid}.cards.md").write_text(text or "", encoding="utf-8")
    out = parse_lead(text)
    if out is None:
        log.warning("[lead %s] card run: no parseable # Lead block — again later", sid)
        return
    started, left, later = [], [], []
    for r in out["recommend"]:
        t = by_id.pop(r["id"], None)
        if t is None:
            continue
        if later:   # full already: the rest comes when there is room again
            later.append(t)
            continue
        if not r.get("auto"):
            left.append((t, r["note"]))
            continue
        try:
            if r["update"]:
                stamp = time.strftime("%d.%m.%Y %H:%M")
                changed = await asyncio.to_thread(
                    _patch, api_base, f"/api/tasks/{t['id']}",
                    {"details": f"{t.get('details') or ''}\n\nStand {stamp} (Lead): {r['update']}"})
                t = {**t, "updated_at": (changed or {}).get("updated_at")}
        except Exception as e:  # noqa: BLE001 — never start it with a text known to be out of date
            left.append((t, f"der Text ließ sich nicht aktualisieren ({e})"))
            continue
        result, why = await asyncio.to_thread(nominate, api_base, t, r)
        if result == "started":
            started.append(t)
        elif result == "limit":
            later.append(t)
            room = why
        else:
            left.append((t, "; ".join(why) or r["note"]))
    state, now = scouts.load_state(control, sid), time.time()
    for t in started:
        (state.get("card_looks") or {}).pop(str(t["id"]), None)
    for t, _ in left:
        _look(state, t, now, True)
    for t in later:
        (state.get("card_looks") or {}).pop(str(t["id"]), None)
    scouts.save_state(control, sid, state)
    log.info("[lead %s] card run done: started %s, left %s, waiting for room %s", sid, [t["id"] for t in started],
             [t["id"] for t, _ in left], [t["id"] for t in later])
    lines = []
    if started:
        lines.append("Gestartet: " + ", ".join(f"#{t['id']}" for t in started)
                     + " — je ein Eintrag darüber, mit „Task stoppen“.")
    if later:
        lines.append("Kommt dran, sobald Platz ist: " + ", ".join(f"#{t['id']}" for t in later) + f" ({'; '.join(room)}).")
    new = [(t, why) for t, why in left if t.get("idea")]
    left = [(t, why) for t, why in left if not t.get("idea")]
    if new:
        lines.append("Neue dringende Ideen, nicht gestartet (der tägliche Lauf sieht sie noch einmal an):\n" + "\n".join(
            f"· #{t['id']} {t['title'][:70]} — {why}" for t, why in new))
    if any(not t.get("idea") for t in rows["cards"]):
        left += [(t, "; ".join(t["reasons"])) for t in rows["kept"]]
    if left:
        lines.append("Nicht gestartet, die Karte gilt weiter:\n" + "\n".join(
            f"· #{t['id']} {t['title'][:70]} — {why}" for t, why in left))
    if lines:
        await asyncio.to_thread(_post, api_base, f"/api/notify/{scout['channel']}", {
            "title": f"Autopilot: Vorschläge durchgesehen, {len(started)} gestartet", "source": "lead", "level": "info",
            "text": "\n\n".join(lines)})


async def run_lead(scout: dict, team_dir: Path, control: Path, label: str, cwd: str, api_base: str) -> None:
    sid = str(scout["id"])
    state = scouts.load_state(control, sid)
    persona = pipeline.load_role(str(scout.get("role") or "lead")).body
    assignment = ""
    path = team_dir / "scouts" / f"{sid}.md"
    if path.exists():
        assignment = path.read_text(encoding="utf-8").strip()
    tasks = await asyncio.to_thread(tasks_api.list_tasks)
    # The default list hides done tasks — fetch them for results + follow-ups.
    done = [t for t in await asyncio.to_thread(tasks_api.list_tasks, "done") if t.get("status") == "done"]
    ideas = sorted((t for t in tasks if t["status"] in ("new", "refined")), key=lambda t: (t["prio"], t["id"]))
    try:
        backlog = sorted((t for t in await asyncio.to_thread(tasks_api.list_tasks, "backlog")
                          if t.get("status") == "backlog" and t.get("mode") != "pipeline"),
                         key=lambda t: (t["prio"], t["id"]))[:BACKLOG_MAX]
    except Exception as e:  # noqa: BLE001
        log.warning("[lead %s] backlog unavailable: %s", sid, e)
        backlog = []
    active = [t for t in tasks if t["status"] in ACTIVE]
    finished = done + [t for t in tasks if t["status"] == "blocked"]
    ledger = scouts.ledger_text(finished, limit=30)
    seen_done = set(state.get("followups_seen") or [])
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - FOLLOW_DAYS * 86400))
    just_done = [t for t in done if t.get("mode") == "pipeline"
                 and t["id"] not in seen_done and (t.get("updated_at") or "") >= cutoff]
    budget = await asyncio.to_thread(_budget, api_base)
    handled = set(state.get("watchdog_handled") or [])
    try:
        raw_alerts = await asyncio.to_thread(_get, api_base, "/api/watchdog")
    except Exception as e:  # noqa: BLE001
        log.warning("[lead %s] watchdog alerts unavailable: %s", sid, e)
        raw_alerts = []
    alerts = [{**a, "id": a["seq"], "key": f"{a['channel']}:{a['seq']}"} for a in raw_alerts
              if f"{a['channel']}:{a['seq']}" not in handled][-WATCHDOG_MAX:]
    sitting = Sitting(control, sid, state)
    try:
        sitting.load(await asyncio.to_thread(_get, api_base, "/api/tasks/closeout"))
    except Exception as e:  # noqa: BLE001
        log.warning("[lead %s] closeout list unavailable: %s", sid, e)
    prompt = build_prompt(scout, label, ideas, active, ledger, budget, assignment, persona, just_done,
                          decisions.prompt_section(control), alerts, backlog, sitting.done, sitting.waiting)
    log.info("[lead %s] starting (%d ideas, %d in backlog, %d running)", sid, len(ideas), len(backlog), len(active))
    text, tools = await scouts._run_agent(prompt, scout.get("model"), cwd, None)
    (control / "scouts").mkdir(parents=True, exist_ok=True)
    (control / "scouts" / f"{sid}.last.md").write_text(text or "", encoding="utf-8")
    out = parse_lead(text)
    if out is None:
        log.warning("[lead %s] no parseable # Lead block — not counted, retry next round", sid)
        state.update(last_error="no # Lead block", last_attempt=time.time())
        scouts.save_state(control, sid, state)
        return

    by_id = {t["id"]: t for t in ideas}
    parked_ids = {t["id"]: t for t in backlog}
    limit = int(scout.get("max_proposals") or 3)  # new per run; earlier ones may still wait
    starts = bool(out["recommend"]) and await asyncio.to_thread(_starts_itself, api_base)
    proposed, started, parked, closed, ticked, kept = [], [], [], [], [], []
    for r in out["recommend"][:limit]:
        t = by_id.get(r["id"]) or parked_ids.get(r["id"])
        if t is None or t.get("proposed_at"):
            continue
        try:
            if t["id"] in parked_ids:
                # Back from "later": an idea again, then proposed as usual.
                await asyncio.to_thread(_post, api_base, f"/api/tasks/{t['id']}/restore", {})
                result, why = "refused", ["er kommt gerade aus dem Backlog"]
            else:
                result, why = await asyncio.to_thread(nominate, api_base, t, r)   # never one from "later"
            if result == "started":
                started.append(t)
                continue
            reason = "; ".join(why) or r["auto_why"]
            note = r["note"] + (f"\n\nDer Autopilot startet ihn nicht selbst, weil: {reason}" if starts and reason else "")
            card = await asyncio.to_thread(_post, api_base, f"/api/tasks/{t['id']}/propose",
                                           {"note": note[:4000], **_complexity_fields(r)})
            proposed.append(t)
            # Just judged: no card run for it today. Left without a reason: one looks again soon.
            if result == "refused" and reason and (card or {}).get("updated_at"):
                _look(state, card, time.time(), True)
        except Exception as e:  # noqa: BLE001
            log.warning("[lead %s] propose #%s failed: %s", sid, t["id"], e)
    for r in out["park"]:
        t = by_id.get(r["id"])
        if t is None and r["id"] in parked_ids and (r["close"] or r["done"]) and r["into"] is None:
            t = parked_ids[r["id"]]   # tidy the backlog: only close / done
        if t is None:
            continue
        if r["into"] is not None and r["into"] not in by_id and r["into"] not in {x["id"] for x in tasks}:
            r["into"] = None  # unknown target: park instead
        if not from_scout(t):
            kept.append((t, r))
            continue
        try:
            if r["into"] is not None:
                await asyncio.to_thread(_post, api_base, f"/api/tasks/{t['id']}/merge",
                                        {"into": r["into"], "note": r["reason"]})
                closed.append((t, f"in #{r['into']} zusammengelegt — {r['reason']}"))
            elif r["done"]:
                await asyncio.to_thread(_post, api_base, f"/api/tasks/{t['id']}/done", {})
                ticked.append((t, r["reason"]))
            elif r["close"]:
                await asyncio.to_thread(_post, api_base, f"/api/tasks/{t['id']}/close", {"reason": r["reason"]})
                closed.append((t, r["reason"]))
            else:
                await asyncio.to_thread(_post, api_base, f"/api/tasks/{t['id']}/park", {"reason": r["reason"]})
                parked.append((t, r["reason"]))
        except Exception as e:  # noqa: BLE001
            log.warning("[lead %s] park #%s failed: %s", sid, t["id"], e)

    created, not_created, made = await _create_follow_ups(sid, out["create"], CREATE_MAX)
    by_alert = {a["id"]: a for a in alerts}
    fixes, dismiss = [], []
    for w in out["watchdog"]:
        items = [by_alert[i] for i in w["alerts"] if i in by_alert]
        if not items:
            continue
        handled |= {a["key"] for a in items}
        if w["action"] == "fix":
            src = ", ".join(f"{a['channel']} #{a['seq']}" for a in items[:5])
            try:
                t = await asyncio.to_thread(tasks_api.create_task, w["task"]["title"],
                                            f"{w['task']['details']}\n\n{SCOUT_MARK} lead · Watchdog {src})",
                                            w["task"]["prio"], w["task"]["repos"], **scouts.cause(w["task"]))
                await asyncio.to_thread(_post, api_base, f"/api/tasks/{t['id']}/propose",
                                        {"note": f"Watchdog: {w['reason']}", **_complexity_fields(w["task"])})
                fixes.append((t, w, items))
            except Exception as e:  # noqa: BLE001
                log.warning("[lead %s] watchdog fix task failed: %s", sid, e)
        else:
            dismiss.append((w, items))
    state["watchdog_handled"] = sorted(handled)[-3000:]
    state["followups_seen"] = sorted(seen_done | {t["id"] for t in just_done})[-500:]
    closeouts, waitings = sitting.answered(out)
    state.update(last_run=time.time(), last_error=None, last_tools=tools)
    scouts.save_state(control, sid, state)
    log.info("[lead %s] done: proposed %s, parked %s, closed %s, ticked %s", sid, [t["id"] for t in proposed],
             [t["id"] for t, _ in parked], [t["id"] for t, _ in closed], [t["id"] for t, _ in ticked])

    channel = scout.get("channel")
    if not channel:
        for t, _ in [*closeouts, *waitings]:
            sitting.carded(t)
        return
    lines = [out["summary"]] if out["summary"] else []
    if proposed:
        lines.append("Zur Freigabe: " + ", ".join(f"#{t['id']}" for t in proposed)
                     + " — Karten mit „Freigeben & starten“ stehen darüber.")
    if started:
        lines.append("Selbst gestartet: " + ", ".join(f"#{t['id']}" for t in started)
                     + " — je ein Eintrag darüber, mit „Task stoppen“.")
    if created:
        lines.append("Neue Folge-Ideen:\n" + "\n".join(f"#{t['id']} {t['title']}" for t in created))
    if closed:
        lines.append("Geschlossen (wird nicht gemacht):\n" + "\n".join(f"#{t['id']} {t['title']} — {why}" for t, why in closed))
    if ticked:
        lines.append("Als erledigt abgehakt:\n" + "\n".join(f"#{t['id']} {t['title']} — {why}" for t, why in ticked))
    if parked:
        lines.append("Ins Backlog (für später):\n" + "\n".join(f"#{t['id']} {t['title']} — {why}" for t, why in parked))
    for t, r in kept:
        # The user's own task: a card, the user decides.
        close = {"label": "Schließen – wird nicht gemacht", "data": f"close:{t['id']}"}
        park = {"label": "Ins Backlog – vielleicht später", "data": f"park:{t['id']}"}
        if r["into"]:
            first = {"label": f"In #{r['into']} zusammenlegen", "data": f"merge:{t['id']}:{r['into']}"}
        elif r["done"]:
            first = {"label": "Als erledigt abhaken", "data": f"done:{t['id']}"}
        else:
            first = close if r["close"] else park
        # The lead's pick on top; the other ways out (closed stays readable,
        # unlike delete) one tap away; deleting last and spelled out.
        rows = [[first], [b for b in (close, park) if b is not first]
                + [{"label": "Behalten – bleibt offen", "data": f"keep:{t['id']}"}]]
        if not r["into"]:
            rows.append([{"label": "Endgültig löschen", "data": f"delete:{t['id']}"}])
        try:
            await asyncio.to_thread(_post, api_base, f"/api/notify/{channel}", {
                "title": f"Aufräumen: #{t['id']} {t['title']}"[:200], "text": r["reason"], "source": "lead",
                "buttons": rows})
        except Exception as e:  # noqa: BLE001
            log.warning("[lead %s] tidy card #%s failed: %s", sid, t["id"], e)
    if kept:
        lines.append(f"{len(kept)} deiner Tasks würde ich aufräumen — Karten darüber.")
    auto_closed = await _post_closeouts(api_base, channel, sitting, closeouts, created, not_created, made)
    if auto_closed:
        lines.append("Selbst abgeschlossen: " + ", ".join(f"#{t['id']}" for t in auto_closed)
                     + " — je ein Eintrag darüber, mit „Wieder öffnen“.")
        closeouts = [(t, r) for t, r in closeouts if t not in auto_closed]
    if closeouts:
        n_open = sum(1 for _, r in closeouts if r["open"] or r["discuss"])
        lines.append(f"Fertige Tasks: {len(closeouts) - n_open} zum Abschließen"
                     + (f", bei {n_open} ist noch etwas offen" if n_open else "") + " — Karten darüber.")
    await _post_waitings(api_base, channel, sitting, waitings)
    if waitings:
        lines.append(f"{len(waitings)} Task(s) warten auf dich — Karten darüber.")
    for w, items in dismiss:
        key = f"{time.strftime('%Y%m%d-%H%M%S')}-{abs(hash((w['group'], items[0]['key']))) % 100000}"
        spec = {"alerts": {}, "reason": w["reason"], "group": w["group"], "created": time.time()}
        for a in items:
            spec["alerts"].setdefault(a["channel"], []).append(a["seq"])
        try:
            (control / "watchdog").mkdir(parents=True, exist_ok=True)
            (control / "watchdog" / f"{key}.json").write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
            n = len(items)
            await asyncio.to_thread(_post, api_base, f"/api/notify/{channel}", {
                "title": f"Watchdog: {n} Meldung{'en' if n != 1 else ''} löschen? {w['group']}"[:200],
                "text": w["reason"] + "\n\n" + "\n".join(
                    f"· {str(a.get('ts') or '')[11:16]} {a.get('title') or ''}" for a in items[:8])
                        + (f"\n· … und {n - 8} weitere" if n > 8 else ""),
                "source": "lead",
                "buttons": [[{"label": f"Löschen ({n})", "data": f"wdel:{key}"},
                             {"label": "Behalten", "data": f"wkeep:{key}"}]]})
        except Exception as e:  # noqa: BLE001
            log.warning("[lead %s] watchdog card failed: %s", sid, e)
    if fixes:
        lines.append("Watchdog → Fix vorgeschlagen:\n" + "\n".join(
            f"#{t['id']} {t['title']} ({len(items)} Meldung{'en' if len(items) != 1 else ''})" for t, _, items in fixes))
    if dismiss:
        lines.append(f"Watchdog: {sum(len(i) for _, i in dismiss)} Meldungen würde ich löschen "
                     f"({len(dismiss)} Gruppe{'n' if len(dismiss) != 1 else ''}) — Karten mit Begründung darüber.")
    if not lines:
        lines.append("Nichts Neues zum Starten.")
    lines.append("Antworte hier, um die Vorschläge zu besprechen.")
    title = (f"Lead: {len(proposed)} zur Freigabe" + (f", {len(started)} selbst gestartet" if started else "")
             + (f", {len(closed)} geschlossen" if closed else "")
             + (f", {len(ticked)} abgehakt" if ticked else "") + (f", {len(parked)} ins Backlog" if parked else "")
             + (f", {len(created)} neue Folge-Ideen" if created else "")
             + (f", {len(fixes)} Watchdog-Fix" if fixes else ""))
    try:
        await asyncio.to_thread(scouts._notify_patient, api_base, channel, title, "\n\n".join(lines), f"lead:{sid}")
    except Exception as e:  # noqa: BLE001
        log.warning("[lead %s] channel notify failed: %s", sid, e)
