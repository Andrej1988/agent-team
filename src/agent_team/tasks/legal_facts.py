"""What a legal text states as fact, and whether its new version still states it
(docs/TASKS-V2.md, "Nur der Wortlaut").

``click_rules.wording`` asks this before an adviser may confirm a change: code
sets the limit of what can be confirmed at all. Facts are periods (30 Tage,
sechs Monate, unbegrenzt), numbers, addresses and links, compared in the order
of the text: two periods that changed places are not the same text. In doubt
the answer is "something else", and the user decides.
"""

from __future__ import annotations

import html
import math
import re
from collections import Counter
from difflib import SequenceMatcher
from typing import Iterable, Optional, Union

Fact = Union[float, str]    # a period in hours, or the text of another fact

# Numbers, addresses, links. Not the date a text was revised, a norm or a task's number.
_FACT = re.compile(r"[^\s<>\"'()|*]*(?:\d|@|://)[^\s<>\"'()|*]*")
_NORM = re.compile(r"(\b(Art(ikel|icle)?|Abs(atz)?|Satz|lit|Nr|Ziff(er)?|ErwG|Recital)\b\.?|§+)\s*\d+[a-z]?\b", re.I)
_LAYOUT = re.compile(r"""\b(class|id|style)=("[^"]*"|'[^']*')|</?h\d\b""", re.I)
_REVISED = re.compile(r"\b(Stand|Fassung|as of|last updated)\b\W{0,12}(vom )?(\d{1,2}\.\s?(\w+|\d{1,2}\.)\s?\d{4}|\w+ \d{1,2}, \d{4}|\d{4}-\d\d-\d\d)|#\d+", re.I)
_TAG = re.compile(r"<[^<>]*>")

_ONE = dict.fromkeys("ein eine einen einem einer eines one an a".split(), 1.0)      # an article, only a number before a unit
_WORDS = {
    "anderthalb": 1.5, "eineinhalb": 1.5, "zwei": 2, "zweieinhalb": 2.5, "drei": 3, "vier": 4, "fünf": 5, "fuenf": 5, "sechs": 6, "sieben": 7,
    "acht": 8, "neun": 9, "zehn": 10, "elf": 11, "zwölf": 12, "zwoelf": 12, "vierzehn": 14, "fünfzehn": 15, "achtzehn": 18, "zwanzig": 20,
    "einundzwanzig": 21, "vierundzwanzig": 24, "achtundzwanzig": 28, "dreißig": 30, "dreissig": 30, "sechsunddreißig": 36, "achtundvierzig": 48,
    "sechzig": 60, "zweiundsiebzig": 72, "neunzig": 90, "hundert": 100,
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fourteen": 14,
    "thirty": 30, "sixty": 60, "ninety": 90}
_HOURS = {"sekunde": 1 / 3600, "minute": 1 / 60, "stunde": 1, "hour": 1, "tag": 24, "day": 24, "woche": 168, "week": 168, "monat": 730, "month": 730,
          "quartal": 2190, "vierteljahr": 2190, "halbjahr": 4380, "jahr": 8760, "year": 8760, "jahrzehnt": 87600, "decade": 87600}
_STEMS = {"stünd": 1, "täg": 24, "tages": 24, "wöch": 168, "wochen": 168, "monat": 730, "monats": 730, "jähr": 8760, "jahres": 8760}
_PART = {"halb": 0.5, "viertel": 0.25}


def _any(words: Iterable[str]) -> str:
    return "|".join(sorted(words, key=len, reverse=True))


_NUM = rf"\d+(?:[.,]\d+)?|{_any({**_WORDS, **_ONE})}"
_PERIOD = re.compile("|".join((
    # kept without end; "dauerhaft gelöscht" is the opposite
    r"\b(?P<endless>(?:un(?:begrenzt|befristet)|endlos|dauerhaft|permanent|indefinite)\w*(?!\s+(?:und\s+\w+\s+)?(?:gelöscht|entfernt|vernichtet|deleted|removed|erased))"
    r"|für immer|auf (?:unbestimmte|unbegrenzte) zeit|auf dauer|(?:zeitlich )?nicht (?:zeitlich )?(?:begrenzt|befristet)|ohne (?:\w+ )?(?:frist|begrenzung)|forever"
    r"|(?:nie(?:mals)?|nicht|never|not) (?:\w+ )?(?:gelöscht|deleted|erased))\b",
    rf"\b(?P<vague>mehrere|einige|wenige|paar|viele|several|few|some|many)n?\s+(?P<vague_unit>{_any(_HOURS)})",
    rf"\b(?P<half>(?:(?:eine?[mnrs]?\s+)?halbe[nrs]?|half(?:\s+an?)?)\s+)(?P<half_unit>{_any(_HOURS)})(?:e?[ns]?)\b",
    rf"\b(?P<n>{_NUM})[\s-]*(?P<unit>{_any(_HOURS)})(?:e?[ns]?)\b",
    # 14-tägig, zweijährig, monatlich, Jahresfrist
    rf"\b(?P<stem_n>{_any(_PART)}|{_NUM})?-?(?P<stem>{_any(_STEMS)})(?:ig\w*|lich\w*|frist\w*)\b",
)), re.I)
_REST = re.compile(rf"(?P<fact>{_FACT.pattern})|\b(?P<count>{_any(_WORDS)})\b|\b(?P<least>mindestens|wenigstens|frühestens|at least)\b"
                   rf"|^\s*(?P<bare>{_any(_HOURS)})(?:e?[ns]?)\b", re.I | re.M)
_WHOLE = 60     # a line this long is a sentence by itself: it may move


def _number(text: Optional[str]) -> float:
    text = (text or "1").lower()
    known = {**_WORDS, **_ONE, **_PART}
    return float(known[text]) if text in known else float(text.replace(",", "."))


def _period(m: re.Match) -> Fact:
    if m["endless"]:
        return math.inf
    if m["vague"]:
        return f"{m['vague'].lower()} {m['vague_unit'].lower()}"
    if m["half"]:
        return 0.5 * _HOURS[m["half_unit"].lower()]
    if m["stem"]:
        return _number(m["stem_n"]) * _STEMS[m["stem"].lower()]
    return _number(m["n"]) * _HOURS[m["unit"].lower()]


def facts(lines: Iterable[str]) -> list[Fact]:
    """What ``lines`` state, in the order of the text. A sentence goes over
    line breaks; a number or a unit whose other half stands in a line that did
    not change counts by itself."""
    text = html.unescape("\n".join(lines))
    for strip in (_LAYOUT, _REVISED, _NORM):
        text = strip.sub(" ", text)
    text = _TAG.sub(lambda m: f" {' '.join(_FACT.findall(m[0]))} ", text)
    out: list[tuple[int, Fact]] = []

    def take(m: re.Match) -> str:
        out.append((m.start(), _period(m)))
        return " " * len(m[0])
    for m in _REST.finditer(_PERIOD.sub(take, text)):
        if m["count"]:
            out.append((m.start(), f"{_number(m['count']):g}"))
        elif m["least"]:
            out.append((m.start(), "at least"))
        elif m["bare"]:
            out.append((m.start(), f"unit {m['bare'].lower()}"))
        elif t := m["fact"].strip(".,;:!?"):
            out.append((m.start(), t))
    return [f for _, f in sorted(out, key=lambda x: x[0])]


def _changed(old: list[str], new: list[str]) -> tuple[list[str], list[str]]:
    """Without the long lines that stand in both, only elsewhere."""
    flat = lambda x: " ".join(x.split())  # noqa: E731
    both = Counter(map(flat, old)) & Counter(map(flat, new))
    out = []
    for lines in (old, new):
        left, keep = Counter({x: n for x, n in both.items() if len(x) >= _WHOLE}), []
        for x in lines:
            if left[flat(x)] > 0:
                left[flat(x)] -= 1
                x = "."      # what stood before and after it is no sentence
            keep.append(x)
        out.append(keep)
    return out[0], out[1]


def compare(old: list[str], new: list[str]) -> Optional[bool]:
    """False = both say the same, True = the new one also names new or shorter
    periods, None = something else is different: a longer period, an endless one
    or one that is no longer named, an amount, an address, a link, or the same
    ones in another order."""
    a, b = map(facts, _changed(old, new))
    less = False
    for op, i, j, x, y in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        gone, come = a[i:j], b[x:y]
        if (len(come) < len(gone) or any(isinstance(f, str) or f == math.inf for f in come) or any(isinstance(f, str) for f in gone)
                or gone and (any(n > o for o, n in zip(gone, come)) or max(come) > max(gone))):
            return None
        less = True
    return less
