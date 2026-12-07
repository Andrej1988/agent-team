"""The Claude CLI's usage/spend-limit notice, recognised in agent text.

When the account is out of quota the CLI does not raise: the turn "answers"
with a short notice such as ``You've hit your … limit · … · your 5-hour limit
resets 11:30pm (Europe/Berlin)``. Callers that loop on their own (the chat
autopilot) must recognise it, or they retry every few seconds and fill the
chat with copies of it.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Machine-generated markers: never part of prose the agent writes itself.
_MARKERS = ("cc_cli_limit_message", "usage_limit_exceeded")
# Prose phrasings, trusted only in a short message (the notice is ~150 chars;
# an agent writing *about* limits writes far more).
_PHRASES = ("monthly usage limit", "monthly spend limit", "org's monthly", "usage limit reached",
            "claude usage limit", "hit your monthly", "you've hit your", "manage usage credits")
_MAX_CHARS = 600
# The chosen model needs extra usage credits the cap refuses: retrying the same
# model fails again at once, waiting does not help.
_MODEL_BLOCKED = ("switch to another model", "manage usage credits")

_RESET_RE = re.compile(
    r"(?:resets?|try again)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?(?![\d:])", re.I)
_TZ_RE = re.compile(r"\(([A-Za-z]+(?:/[A-Za-z0-9_+-]+)+)\)")


def is_limit_notice(text: str) -> bool:
    s = (text or "").strip().lower()
    if any(m in s for m in _MARKERS):
        return True
    return len(s) <= _MAX_CHARS and any(p in s for p in _PHRASES)


def model_blocked(text: str) -> bool:
    s = (text or "").lower()
    return any(m in s for m in _MODEL_BLOCKED)


def reset_at(text: str, now: float) -> Optional[float]:
    """The next moment (epoch seconds, after ``now``) of the reset clock time
    the notice names, in the time zone it names (else local time)."""
    m = _RESET_RE.search(text or "")
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower().replace(".", "")
    if ap == "pm" and h < 12:
        h += 12
    elif ap == "am" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None
    tz = None
    tzm = _TZ_RE.search(text)
    if tzm:
        try:
            tz = ZoneInfo(tzm.group(1))
        except (ZoneInfoNotFoundError, ValueError):
            tz = None
    base = datetime.fromtimestamp(now, tz) if tz else datetime.fromtimestamp(now)
    at = base.replace(hour=h, minute=mi, second=0, microsecond=0)
    if at.timestamp() <= now:
        at += timedelta(days=1)
    return at.timestamp()
