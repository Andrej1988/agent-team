"""Credentials must not reach a log: not in a message, not in a traceback of
a logged, an uncaught or a thread's exception, not through the CLI filter."""

from __future__ import annotations

import io
import logging
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

from agent_team import log_redaction as lr

SRC = Path(__file__).resolve().parents[1] / "src"
SECRET = "sk-ant-" + "api03-" + "Zz9" * 12


@contextmanager
def installed():
    """install() as in a fresh process, stderr captured. Used inside the test
    and not as a fixture: pytest sets its own hooks right before the call."""
    err = io.StringIO()
    before = (sys.excepthook, threading.excepthook, sys.stderr, logging.getLogRecordFactory())
    sys.excepthook, threading.excepthook, sys.stderr = sys.__excepthook__, threading.__excepthook__, err
    logging.setLogRecordFactory(logging.LogRecord)
    try:
        lr.install()
        yield err
    finally:
        sys.excepthook, threading.excepthook, sys.stderr = before[:3]
        logging.setLogRecordFactory(before[3])


def _error():
    try:
        raise RuntimeError(f"401 for key {SECRET}")
    except RuntimeError as e:
        return e


def test_uncaught_exception():
    with installed() as err:
        e = _error()
        sys.excepthook(type(e), e, e.__traceback__)
    out = err.getvalue()
    assert SECRET not in out and lr.REDACTED in out
    assert "Traceback" in out and "RuntimeError: 401 for key" in out      # still useful


def test_uncaught_exception_in_a_thread():
    def work():
        raise _error()

    with installed() as err:
        t = threading.Thread(target=work, name="poller")
        t.start()
        t.join(10)
    out = err.getvalue()
    assert SECRET not in out and lr.REDACTED in out
    assert "Exception in thread poller" in out and "RuntimeError" in out


def test_a_thread_that_exits_on_purpose_is_silent():
    with installed() as err:
        t = threading.Thread(target=lambda: sys.exit(1))
        t.start()
        t.join(10)
    assert err.getvalue() == ""


def test_log_message_arguments_and_traceback():
    out = io.StringIO()
    log = logging.Logger("redaction-test")
    log.addHandler(logging.StreamHandler(out))
    with installed():
        log.warning("key is %s", SECRET)
        e = _error()
        log.error("call failed", exc_info=(type(e), e, e.__traceback__))
    text = out.getvalue()
    assert SECRET not in text and text.count(lr.REDACTED) >= 2
    assert "key is" in text and "Traceback" in text


def test_install_twice_wraps_once():
    with installed():
        factory, hook = logging.getLogRecordFactory(), sys.excepthook
        lr.install()
        assert logging.getLogRecordFactory() is factory and sys.excepthook is hook


def test_a_hook_someone_else_set_stays():
    def mine(*a):
        pass

    with installed():
        sys.excepthook = threading.excepthook = mine
        logging.setLogRecordFactory(logging.LogRecord)
        lr.install()
        assert sys.excepthook is mine and threading.excepthook is mine


def test_a_real_process_that_dies_with_the_secret():
    code = ("from agent_team import log_redaction as lr; lr.install(); "
            "raise RuntimeError('key sk-ant-' + 'api03-' + 'Zz9' * 12)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(SRC)})
    assert r.returncode == 1 and SECRET not in r.stderr and lr.REDACTED in r.stderr


def test_filter_and_in_place(tmp_path, capsys):
    r = subprocess.run([sys.executable, str(SRC / "agent_team" / "log_redaction.py")], text=True,
                       input=f"a\nkey {SECRET}\n", capture_output=True)
    assert r.returncode == 0 and SECRET not in r.stdout and r.stdout.startswith("a\nkey ")
    dirty, clean = tmp_path / "dirty.log", tmp_path / "clean.log"
    dirty.write_text(f"key {SECRET}\n")
    dirty.chmod(0o640)
    clean.write_text("nothing here\n")
    assert lr._main(["--in-place", str(dirty), str(clean)]) == 0
    assert SECRET not in dirty.read_text() and dirty.stat().st_mode & 0o777 == 0o640
    assert clean.read_text() == "nothing here\n"
    assert "1 file(s) changed" in capsys.readouterr().err
    assert lr._main(["--wat"]) == 2
