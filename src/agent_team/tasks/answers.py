"""What a tap on a stage's answer does, and what it does not (docs/TASKS-V2.md, "Fragekarten").

A tap sends the text of the answer to the stage and nothing else: it opens no
access, changes no setting, and nobody else starts to work because of it. (The
one exception are the app's own answers for locked services, service_lock.py.)
Stages kept offering more: "the release stage may use docker exec there",
"whoever runs the proxy allows it". The user tapped, the stage was refused
again and asked the same once more. So

* what only the user can do is named as their job: ``option_steps`` carries the
  exact steps, the button says that it is done;
* an answer that leaves open who acts goes back to the stage once, before the
  user sees it (``unclear``, worker/pipeline.ask_about_answers);
* one that still promises an opening gets a note on the card (``note``).

The words below are German because the stages write their answers in German.
"""

from __future__ import annotations

import re
from typing import Iterable

USER_DECISION = "Entscheidung des Users:"
DONE = ("Der User sagt mit diesem Tipp, dass er das selbst schon gemacht hat. Prüf zuerst, ob es gewirkt hat, und mach "
        "dann weiter. Seine Schritte waren:")
NOTHING_OPENS = ("Hinweis der App: Der Tipp schickt der Stufe nur diese Antwort. Er öffnet keine Sperre und gibt "
                 "niemandem sonst Bescheid.")

# What is closed, and the words for opening it.
_DOOR = re.compile(
    r"prox(?:y|ies)|allowlist|whitelist|erlaubnisliste|berechtigung|schreibrecht|leserecht|zugriff|sperre|schutzregel"
    r"|docker[ -]exec|docker\.sock|\bsocket\b|\bmount|\b(?:read-only|schreib|lese)[ -]login\b", re.I)
_OPEN = re.compile(
    r"freigeb|freigib|freigegeben|freischalt|\bfreigabe|\b(?:gebe|gibst|gibt|geben|schalte|schaltet)\b.*\bfrei\b|erlaub"
    r"|\böffn|geöffnet|aufnehm|aufgenommen|\bnehme\b.*\bauf\b|entsperr|einbind|eingebunden|erteil|eintrag|eingetragen"
    r"|\b(?:darf|dürfen)\b|\b(?:bekommt|erhält)\b.*(?:zugriff|recht\b)", re.I | re.S)
# Somebody whom nobody tells about the tap.
_OTHERS = re.compile(
    r"\b(?:(?:der|die|ein|vom|beim|durch) (?:den )?(?:[\w-]+-)?|[\w-]+-)(?:betreiber|operator|administrator)\b(?!-)"
    r"|\bder lead\b|\bdeployer\b", re.I)
# Who is meant? "Ich" is the stage for one reader and the user for the other.
_WHO = re.compile(
    r"\bich\b|\bder (?:user|nutzer)\b|\bein mensch\b|\bvon hand\b|\bmanuell|\b(?:auf dem|vom|am) host\b"
    r"|\bdu (?:selbst|führst|machst|startest|stellst|legst|trägst|baust|gibst|löschst|änderst|öffnest|meldest|erstellst)\b",
    re.I)
_CONSENT = re.compile(r"freigeb|freigib|freigegeben|freischalt|\bfreigabe|erlaub|gestatte|entsperr|\böffn", re.I)


def opens_nothing(option: str) -> bool:
    """Does this answer read as if the tap opened something closed, or as if
    somebody else then acted? Meant to miss some rather than to hit a plain
    consent: the note stands on the user's card."""
    return bool(_OTHERS.search(option) or _DOOR.search(option) and _OPEN.search(option))


def unclear(options: list[str], steps: list[str]) -> list[int]:
    """Indexes of the answers that leave open who does it, or whether the tap
    opens something. Meant to hit too many rather than too few: the stage only
    looks at its words once more."""
    return [i for i, o in enumerate(options) if not (i < len(steps) and steps[i])
            and (opens_nothing(o) or _WHO.search(o) or _CONSENT.search(o))]


def note(res) -> None:
    """Say on the card what the tap does not do. Not for the app's own answers
    for locked services, which do open something, nor where the user's steps are named."""
    if res.verdict != "needs_input" or res.unlock:
        return
    hit = {i for i, o in enumerate(res.options) if opens_nothing(o) and not (i < len(res.option_steps) and res.option_steps[i])}
    if hit:
        details = res.option_details if len(res.option_details) == len(res.options) else [""] * len(res.options)
        # First: the card cuts a long detail at its end.
        res.option_details = [f"{NOTHING_OPENS}\n{d}".strip() if i in hit else d for i, d in enumerate(details)]


def tapped(option: str, steps: str = "") -> str:
    """What the stage gets when the user taps ``option``."""
    return f"{USER_DECISION} {option}" + (f"\n\n{DONE}\n{steps}" if steps else "")


def only_consent(answer: str, opened: Iterable[str] = ()) -> bool:
    """Is this a tapped answer that changed nothing by itself?"""
    return answer.startswith(USER_DECISION) and not list(opened) and DONE not in answer
