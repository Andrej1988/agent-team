"""Trigger files only the user's click may set.

"Übernehmen" (``worktrees/<task>.apply``) and "Jetzt laufen lassen"
(``scouts/<id>.run``) reach the project's worker as a file the web app
writes. In the control dir every stage agent could write that file itself —
the worker container has it writable. So with ``AT_TRIGGER_DIR`` (web app:
root, one folder per project) and ``TASKS_TRIGGER_DIR`` (worker: its
project's folder, mounted read-only) they live in a folder of their own:

    web app   writes  <AT_TRIGGER_DIR>/<project>/worktrees/<task>.apply
    worker    reads   <TASKS_TRIGGER_DIR>/worktrees/<task>.apply
              and reports it taken over the API; the web app removes it

The worker starts nothing before the web app confirmed the removal, so a
restart cannot run the same click twice. Files at the old place in the
control dir then start nothing (the worker drops them). Without the
variables everything stays in the control dir as before (local mode,
existing setups).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger(__name__)


def _env_path(name: str) -> Optional[Path]:
    return Path(os.environ[name]) if os.environ.get(name) else None


WEB_ROOT = _env_path("AT_TRIGGER_DIR")
WORKER_DIR = _env_path("TASKS_TRIGGER_DIR")
_lock = threading.Lock()


# ---- web app -------------------------------------------------------------------

def web_dir(project) -> Path:
    """Where the web app puts ``project``'s triggers."""
    return WEB_ROOT / project.id if WEB_ROOT else project.control_dir


def request(path: Path) -> None:
    """The user's click: (re)write the trigger; its content names this click."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        path.write_text(repr(time.time()))


def confirm_taken(path: Path, stamp: str) -> bool:
    """The worker took the click named ``stamp``: remove exactly that trigger.
    False when it is gone or a newer click replaced it."""
    with _lock:
        try:
            if path.read_text() != stamp:
                return False
            path.unlink()
        except OSError:
            return False
    # Any caller on the internal network can report a trigger taken (the
    # stamp is readable there). That starts nothing, it only makes a click
    # vanish — this line is the trace of it.
    log.info("trigger %s taken (click %r)", path, stamp[:64])
    return True


# ---- worker --------------------------------------------------------------------

def worker_dir(control: Path) -> Path:
    return WORKER_DIR or control


def describe(control: Optional[Path]) -> str:
    """For the worker's start log: where it takes the user's taps from. The
    web app must write to the same place (AT_TRIGGER_DIR set or not, as here)."""
    if WORKER_DIR is not None:
        return f"{WORKER_DIR} (TASKS_TRIGGER_DIR; files in {control} are dropped)"
    return f"{control} (control dir; TASKS_TRIGGER_DIR not set)"


def take(path: Path, ack: Callable[[str], object]) -> bool:
    """Consume a trigger before acting on it. In the worker's own control dir
    it is deleted; in the read-only folder ``ack(stamp)`` asks the web app to
    remove it — False (nothing starts, next poll tries again) when that fails."""
    if WORKER_DIR is None:
        path.unlink(missing_ok=True)
        return True
    try:
        ack(path.read_text())
    except Exception as e:  # noqa: BLE001 — API down, trigger replaced meanwhile
        log.info("trigger %s not taken yet: %s", path.name, e)
        return False
    return True


def drop_stale(path: Path) -> bool:
    """A trigger at the old place in the control dir while the read-only
    folder is in use: it starts nothing. True when one was removed — the
    caller tells the user (their tap from before the switch, a web app
    without AT_TRIGGER_DIR, or a file an agent wrote)."""
    if WORKER_DIR is None or not path.exists():
        return False
    log.warning("ignored %s: triggers come from %s only", path, WORKER_DIR)
    try:
        path.unlink()
    except OSError:
        return False
    return True


DROPPED_NOTE = ("Am alten Ort (Control-Ordner) lag ein Auftrag „{what}“. Er wurde verworfen und hat nichts "
                "ausgelöst: Solche Aufträge gelten nur noch aus dem Ordner, den allein die App beschreibt.\n\n"
                "War das dein Klick (z. B. kurz vor einer Umstellung), tippe bitte erneut. Kommt die Meldung "
                "nach jedem Klick, fehlt der Web-App AT_TRIGGER_DIR. Hast du nicht geklickt, hat ein Agent "
                "die Datei angelegt.")
