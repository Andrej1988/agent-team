"""What a legal text states as fact, and whether its new version still states it
(docs/TASKS-V2.md, "Nur der Wortlaut").

``click_rules.wording`` asks this before an adviser may confirm a change: code
sets the limit of what can be confirmed at all. Facts are periods (30 Tage,
fünfundvierzig Tage, unbegrenzt, sofort), what turns them round (mindestens,
länger als, solange), a unit of time without a number, other numbers, addresses
and links, compared in the order of the text: two periods that changed places
are not the same text. In doubt the answer is "something else", and the user
decides. Who gets data, what for, and whether a sentence now says the opposite
code cannot judge: that is what the adviser is asked.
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
_FACT = re.compile(r"[^\s<>\"'()|*\0]*(?:\d|@|://)[^\s<>\"'()|*\0]*|\b(?:[\w-]+\.)+(?:de|com|org|net|eu|app|info|io|at|ch|uk)\b", re.I)
_NORM = re.compile(r"(\b(Art(ikel|icle)?|Abs(atz)?|Satz|lit|Nr|Ziff(er)?|ErwG|Recital)\b\.?|§+)\s*\d+[a-z]?\b", re.I)
_LAYOUT = re.compile(r"""\b(class|id|style)=("[^"]*"|'[^']*')|</?h\d\b""", re.I)
_REVISED = re.compile(r"\b(Stand|Fassung|as of|last updated)\b\W{0,12}(vom )?(\d{1,2}\.\s?(\w+|\d{1,2}\.)\s?\d{4}|\w+ \d{1,2}, \d{4}|\d{4}-\d\d-\d\d)|#\d+", re.I)
_TAG = re.compile(r"<[^<>]*>")
_AT = re.compile(r"\s?[\[(]at[\])]\s?", re.I)
_INVISIBLE = dict.fromkeys(map(ord, "\u00ad\u200b\u200c\u200d\u2060\ufeff"))    # soft hyphens and the like


def _number_words() -> dict[str, float]:
    """zwei … neunhundertneunundneunzig, two … ninety, spelled as by ``_plain``.
    Not "ein": an article, and a number only in front of a unit."""
    ones = "ein zwei drei vier fuenf sechs sieben acht neun".split()
    low = [*ones, *"zehn elf zwoelf dreizehn vierzehn fuenfzehn sechzehn siebzehn achtzehn neunzehn".split()]
    for ten in "zwanzig dreissig vierzig fuenfzig sechzig siebzig achtzig neunzig".split():
        low += [ten, *(f"{one}und{ten}" for one in ones)]
    out = {word: n for n, word in enumerate(low, 1)}
    out |= {f"{one}einhalb": n + 0.5 for n, one in enumerate(ones, 1)} | {"anderthalb": 1.5, "tausend": 1000}
    for n, one in enumerate(ones, 1):
        for hundred in (f"{one}hundert", *(["hundert"] if n == 1 else [])):
            out |= {hundred: 100 * n, **{f"{hundred}{link}{word}": 100 * n + i for i, word in enumerate(low, 1) for link in ("", "und")}}
    del out["ein"]
    out |= {w: n for n, w in enumerate("two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
                                       "seventeen eighteen nineteen".split(), 2)}
    return out | {w: 10 * n for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}


_WORDS = _number_words()
_ONE = "ein|eine|einen|einem|einer|eines|one|an|a"
_HOURS = {"sekunde": 1 / 3600, "second": 1 / 3600, "minute": 1 / 60, "stunde": 1, "hour": 1, "tag": 24, "day": 24, "woche": 168, "week": 168,
          "monat": 730, "month": 730, "quartal": 2190, "vierteljahr": 2190, "halbjahr": 4380, "jahr": 8760, "year": 8760, "jahrzehnt": 87600,
          "decade": 87600}
_SHORT = {"sek": 1 / 3600, "min": 1 / 60, "std": 1, "h": 1, "d": 24, "wo": 168, "mon": 730, "j": 8760}     # only behind digits
_STEMS = {"minüt": 1 / 60, "stünd": 1, "täg": 24, "tages": 24, "wöch": 168, "wöchent": 168, "wochen": 168, "monat": 730, "monats": 730, "jähr": 8760, "jahres": 8760}
_PART = {"halb": 0.5, "viertel": 0.25}
_WORKDAYS = {"werk": 7 / 6, "arbeits": 7 / 5, "bank": 7 / 5, "geschäfts": 7 / 5}      # so many make a week


def _any(words: Iterable[str]) -> str:
    return "|".join(sorted(words, key=len, reverse=True))


_NUM = rf"\d+(?:[.,]\d+)?|{_ONE}"
_PERIOD = re.compile("|".join((
    # kept without end; "dauerhaft gelöscht" is the opposite
    r"\b(?P<endless>(?:un(?:begrenzt|befristet|beschränkt)|endlos|dauerhaft|permanent|indefinite)\w*(?!\s+(?:und\s+\w+\s+)?(?:gelöscht|entfernt|vernichtet|deleted|removed|erased))"
    r"|für immer|auf (?:unbestimmte|unbegrenzte) zeit|auf dauer|(?:zeitlich )?nicht (?:zeitlich )?(?:begrenzt|befristet|beschränkt)|ohne (?:\w+ )?(?:frist|begrenzung)|forever"
    r"|(?:nie(?:mals)?|nicht|never|not) (?:\w+ )?(?:gelöscht|deleted|erased))\b",
    r"\b(?P<at_once>sofort\w*|unverzüglich|umgehend|(?:direkt|gleich) (?:nach|danach)|immediately|right after)\b",
    rf"\b(?P<vague>mehrere|einige|wenige|paar|viele|several|few|some|many)[nr]?\s+(?P<vague_unit>{_any(_HOURS)})",
    rf"\b(?P<half>(?:(?:eine?[mnrs]?\s+)?halbe[nrs]?|half(?:\s+an?)?)\s+)(?P<half_unit>{_any(_HOURS)})(?:e?[ns]?)\b",
    # 30 Tage, eines Monats, sechs vollen Monaten, 30 Werktage, 30 (dreißig) Tage
    rf"\b(?P<n>{_NUM})(?:\s*\(\d+\))?[\s)-]*(?:(?:voll|ganz|weiter|zusätzlich|full|more|further)(?:e[nrsm]?)?\s+)?"
    rf"(?:kalender|(?P<workday>{_any(_WORKDAYS)}))?(?P<unit>{_any(_HOURS)})(?:e?[ns]?)\b",
    rf"\b(?P<short_n>\d+(?:[.,]\d+)?)\s?(?P<short>{_any(_SHORT)})\b",
    # 14-tägig, zweijährig, monatlich, Jahresfrist
    rf"\b(?P<stem_n>{_any(_PART)}|{_NUM})?-?(?P<stem>{_any(_STEMS)})(?:ig\w*|lich\w*|frist\w*)\b",
)), re.I)
_REST = re.compile("|".join((
    # At least that long, or as long as something else lasts.
    r"\b(?P<least>mindestens|wenigstens|frühestens|at least|no earlier than|nicht (?:vor|unter)|nicht (?:weniger|früher) als"
    r"|(?<!nicht )(?<!nie )(?<!not )(?<!no )(?:mehr|länger|später|more|longer|later) (?:als|than)"
    r"|(?:über|ab|over)(?=\s+(?:de[mnr]\s+)?[\d\0]))\b|(?P<sign>≥|>=|(?<=\S )>(?=\s*[\d\0]))",
    r"\b(?P<open>so ?lange|bis auf (?:widerruf|weiteres)|bis (?:du|sie|ihr|man|wir)|as long as|until (?:you|we|further))\b",
    rf"(?P<fact>{_FACT.pattern})",
    # A unit without a number: des Folgejahres, Monatsende, jeden Tag; its number may stand in a line that did not change.
    rf"\b(?:kalender|werk|arbeits|folge|vor)?(?P<bare>{_any(_HOURS)})(?:e?[ns]?|(?:e?s|n)?ende[ns]?|e?n?lang)\b",
)), re.I)
_STORES = re.compile(r"lösch|entfern|vernicht|verw[eoi]rf|speicher|(auf)?bewahr|aufgehoben|behalt|delet|eras|remov|stor(e|ing|age)|ke(ep|pt)|retain", re.I)
_NO = re.compile(r"\b(nicht|nichts|kein\w*|nie|niemals|weder|not|no|never|none)\b", re.I)
_NEAR = 24      # so far from "mindestens" to its number
_WHOLE = 60     # a line this long is a sentence by itself: it may move


def _plain(word: str) -> str:
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        word = word.replace(a, b)
    return word


_GLUED = re.compile(rf"(\w+?)((?:{_any({*_STEMS, *_HOURS, 'mal', 'fach'})})\w*)")


def _digits(m: re.Match) -> str:
    """A number word as digits, also in front of a unit: "dreimonatig" -> "3monatig"."""
    word = m[0].lower()
    if (n := _WORDS.get(_plain(word))) is None and (parts := _GLUED.fullmatch(word)):
        n = _WORDS.get(_plain(parts[1]))
        return m[0] if n is None else f"{n:g}{parts[2]}"
    return m[0] if n is None else f"{n:g}"


def _read(lines: Iterable[str]) -> str:
    """The text without what states nothing, every number in digits."""
    text = _LAYOUT.sub(" ", "\n".join(lines))
    text = _TAG.sub(lambda m: f" {' '.join(_FACT.findall(m[0]))} ", text)
    text = _AT.sub("@", html.unescape(text).translate(_INVISIBLE))
    for strip in (_REVISED, _NORM):
        text = strip.sub(" ", text)
    text = re.sub(r"(?<![\d.,])\d{1,3}(?:[.,]\d{3})+(?![.,]?\d)", lambda m: re.sub(r"\D", "", m[0]), text)      # 1.000
    text = re.sub(r"\b[^\W\d_]+\b", _digits, text)
    text = re.sub(r"\b([2-9])0[ -]([1-9])\b(?=[ -][a-z])", r"\1\2", text)      # forty-five days
    return re.sub(r"[^\S\n]+", " ", text)


def _number(text: Optional[str]) -> float:
    text = (text or "1").lower()
    return 1.0 if text in _ONE.split("|") else _PART.get(text) or float(text.replace(",", "."))


def _period(m: re.Match) -> Optional[Fact]:
    if m["endless"]:
        return math.inf
    if m["at_once"]:        # of a deletion; "Du kannst sofort loslegen" is no period
        text, at = m.string, m.start()
        around = text[max(text.rfind(x, 0, at) for x in ".!?|") + 1:min((i for x in ".!?|" if (i := text.find(x, at)) >= 0), default=len(text))]
        return 0.0 if _STORES.search(around) else None
    if m["vague"]:
        return f"{m['vague']} {m['vague_unit']}".lower()
    if m["half"]:
        return 0.5 * _HOURS[m["half_unit"].lower()]
    if m["stem"]:
        return _number(m["stem_n"]) * _STEMS[m["stem"].lower()]
    if m["short"]:
        return _number(m["short_n"]) * _SHORT[m["short"].lower()]
    return _number(m["n"]) * _HOURS[m["unit"].lower()] * _WORKDAYS.get((m["workday"] or "").lower(), 1)


def facts(lines: Iterable[str]) -> list[Fact]:
    """What ``lines`` state, in the order of the text. A sentence goes over
    line breaks; a number or a unit whose other half stands in a line that did
    not change counts by itself."""
    found: list[tuple[int, int, Fact]] = []

    def take(m: re.Match) -> str:
        if (period := _period(m)) is None:
            return m[0]
        found.append((m.start(), m.end(), period))
        return "\0" * len(m[0])
    for m in _REST.finditer(_PERIOD.sub(take, _read(lines))):
        text = ("at least" if m["least"] or m["sign"] else "as long as" if m["open"] else f"unit {m['bare'].lower()}" if m["bare"]
                else m["fact"].strip(".,;:!?"))
        if text:
            found.append((m.start(), m.end(), text))
    out: list[Fact] = []
    end = -_NEAR
    for start, stop, fact in sorted(found, key=lambda x: x[0]):
        if out and out[-1] == "at least" and fact != "at least" and start - end <= _NEAR:
            out[-1] = f"at least {fact}"        # one fact: a shorter one is not less
        else:
            out.append(fact)
        end = stop
    return out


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
    ones in another order. A period where a "nicht" went away is no shorter one:
    "speichern wir nicht" -> "speichern wir 7 Tage"."""
    a, b = map(facts, _changed(old, new))
    less = False
    fewer_no = len(_NO.findall("\n".join(new))) < len(_NO.findall("\n".join(old)))
    for op, i, j, x, y in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        gone, come = a[i:j], b[x:y]
        if (len(come) < len(gone) or any(isinstance(f, str) or f == math.inf for f in come) or any(isinstance(f, str) for f in gone)
                or fewer_no or gone and (any(n > o for o, n in zip(gone, come)) or max(come) > max(gone))):
            return None
        less = True
    return less
