"""Pass the subscription usage every worker run sees on to the web app's
budget pacer (``budget.record`` via ``POST …/api/budget/sample``) — the
worker has its own data folder, so it cannot write the samples itself.

Every Claude run reports ``rate_limit_event`` anyway: forwarding it keeps the
usage display current while only tasks and scouts work, at no cost (the
pacer's own probe is a paid haiku call). At most one post per minute."""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from typing import Optional

log = logging.getLogger("agent-team")

MIN_GAP_S = 60
_last = 0.0


def _api_base() -> str:
    return os.environ.get("TASKS_API_URL", "").rstrip("/")


def forward(info: Optional[dict], source: str, force: bool = False) -> bool:
    """Post one ``rate_limit_info`` dict; never raises. Throttled unless ``force``."""
    global _last
    base = _api_base()
    if not info or not base or (not force and time.monotonic() - _last < MIN_GAP_S):
        return False
    _last = time.monotonic()
    req = urllib.request.Request(f"{base}/api/budget/sample",
                                 data=json.dumps({"info": info, "source": source}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=8).close()
        return True
    except Exception as e:  # noqa: BLE001 — bookkeeping must never break a run
        log.debug("usage sample not forwarded: %s", e)
        return False


def last_info(stream_json: str) -> Optional[dict]:
    """The last ``rate_limit_info`` in a ``claude -p --output-format stream-json`` output."""
    info = None
    for line in stream_json.splitlines():
        if '"rate_limit_event"' not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "rate_limit_event" and isinstance(ev.get("rate_limit_info"), dict):
            info = ev["rate_limit_info"]
    return info
