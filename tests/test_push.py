"""Web Push: who gets a message, and what one bad subscription may do."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import requests

from agent_team import push


@pytest.fixture()
def subs(tmp_path, monkeypatch):
    """Three phones; ``outcome[endpoint]`` is what the push service does."""
    monkeypatch.setattr(push, "DATA_DIR", tmp_path)
    monkeypatch.setattr(push, "KEY_FILE", tmp_path / "vapid_private.pem")
    monkeypatch.setattr(push, "SUBS_FILE", tmp_path / "push_subscriptions.json")
    for name in ("a", "b", "c"):
        push.subscribe({"endpoint": f"https://push-{name}.invalid/{name}", "keys": {"auth": "x"}}, "me", "ua")
    outcome: dict[str, Exception] = {}
    sent = []

    def fake_webpush(sub, payload, **kw):
        exc = outcome.get(sub["endpoint"][-1])
        if exc is not None:
            raise exc
        sent.append((sub["endpoint"][-1], json.loads(payload), kw))

    monkeypatch.setattr(push, "webpush", fake_webpush)
    return SimpleNamespace(outcome=outcome, sent=sent, stored=lambda: sorted(e[-1] for e in push._load()))


def _refused(status):
    return push.WebPushException("refused", response=SimpleNamespace(status_code=status))


def test_every_subscription_gets_the_message(subs):
    res = push.send_all("Titel", "Text", "/inbox")
    assert [r["ok"] for r in res] == [True] * 3
    assert [s[0] for s in subs.sent] == ["a", "b", "c"]
    _, payload, kw = subs.sent[0]
    assert payload == {"title": "Titel", "body": "Text", "url": "/inbox"}
    # a dozing phone gets it too: urgent, and kept for a day
    assert kw["headers"] == {"Urgency": "high"} and kw["ttl"] == 24 * 3600


@pytest.mark.parametrize("status", [404, 410])
def test_a_subscription_that_is_gone_is_removed(subs, status):
    subs.outcome["b"] = _refused(status)
    res = push.send_all("t", "b")
    assert [r["ok"] for r in res] == [True, False, True] and res[1]["status"] == status
    assert subs.stored() == ["a", "c"]


@pytest.mark.parametrize("exc", [
    _refused(500), _refused(429), push.WebPushException("no response"),
    # the push service cannot be reached: pywebpush passes these on as they are
    requests.ConnectionError("no route"), requests.Timeout("timed out"),
    # a stored key the browser sent broken
    ValueError("bad key"),
], ids=["500", "429", "no-response", "connection", "timeout", "bad-key"])
def test_one_failure_does_not_stop_the_rest_and_removes_nothing(subs, exc):
    subs.outcome["a"] = exc
    res = push.send_all("t", "b")
    assert [r["ok"] for r in res] == [False, True, True]
    assert [s[0] for s in subs.sent] == ["b", "c"]
    assert subs.stored() == ["a", "b", "c"]


def test_a_gone_subscription_is_removed_although_another_one_fails(subs):
    subs.outcome.update(a=_refused(410), b=requests.ConnectionError("no route"))
    push.send_all("t", "b")
    assert subs.stored() == ["b", "c"]


def test_without_subscriptions_nothing_happens(tmp_path, monkeypatch):
    monkeypatch.setattr(push, "SUBS_FILE", tmp_path / "none.json")
    assert push.send_all("t", "b") == []


@pytest.mark.parametrize("bad", [None, [], {}, {"endpoint": "https://x.invalid"}, {"keys": {"auth": "x"}}])
def test_an_incomplete_subscription_is_refused(subs, bad):
    with pytest.raises(ValueError):
        push.subscribe(bad, "me", "ua")
    assert subs.stored() == ["a", "b", "c"]


def test_the_same_phone_is_stored_once(subs):
    assert push.subscribe({"endpoint": "https://push-a.invalid/a", "keys": {"auth": "new"}}, "me", "ua" * 200) == 3
    rec = push._load()["https://push-a.invalid/a"]
    assert rec["sub"]["keys"] == {"auth": "new"} and len(rec["ua"]) == 200
    assert push.SUBS_FILE.stat().st_mode & 0o777 == 0o600
