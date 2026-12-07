from datetime import datetime
from zoneinfo import ZoneInfo

from agent_team import limit_notice as ln


def test_recognises_cli_notice_not_prose():
    assert ln.is_limit_notice("You've hit your monthly spend limit · resets 11pm")
    assert ln.is_limit_notice("x" * 2000 + " cc_cli_limit_message")
    assert not ln.is_limit_notice("Die API hat ein rate limit. " + "Details " * 200)
    assert not ln.is_limit_notice("Runde erledigt.")


def test_reset_at_uses_named_zone_and_next_occurrence():
    tz = ZoneInfo("Europe/Berlin")
    now = datetime(2026, 1, 5, 22, 42, tzinfo=tz).timestamp()
    at = ln.reset_at("your 5-hour limit resets 11:30pm (Europe/Berlin)", now)
    assert datetime.fromtimestamp(at, tz) == datetime(2026, 1, 5, 23, 30, tzinfo=tz)
    at = ln.reset_at("resets 5am (Europe/Berlin)", now)
    assert datetime.fromtimestamp(at, tz) == datetime(2026, 1, 6, 5, 0, tzinfo=tz)
    assert ln.reset_at("no time here", now) is None
