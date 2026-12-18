"""A question card nobody answered in time stays answerable: the late answer
reaches the agent as a normal message, exactly once."""

from __future__ import annotations

import asyncio

import pytest

runtime = pytest.importorskip("agent_team.chat.runtime")  # needs claude_agent_sdk (chat image)

from agent_team import projects  # noqa: E402
from agent_team.chat import log as chatlog  # noqa: E402

QUESTIONS = [
    {"question": "Scope?", "header": "Scope", "multi": False,
     "options": [{"label": "Both", "description": ""}, {"label": "Wait", "description": ""}]},
    {"question": "When?", "header": "Time", "multi": False,
     "options": [{"label": "Later", "description": ""}, {"label": "Now", "description": ""}]},
]


def make(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    ch = projects.Channel(id="demo-chat", project="demo", label="Demo", cwd="/tmp")
    rt = runtime.ChannelRuntime(ch, None)
    sent = []

    async def fake_submit(text, *a, **kw):
        sent.append(text)
        return {"ok": True}

    monkeypatch.setattr(rt, "submit", fake_submit)
    return rt, sent


def outcomes(req_id):
    return [e.get("outcome") for e in chatlog.iter_tail("demo-chat")
            if e.get("type") == "resolved" and e.get("req_id") == req_id]


@pytest.mark.parametrize("closed_as", runtime.EXPIRED_OUTCOMES)
def test_late_answer_is_sent_once(tmp_path, monkeypatch, closed_as):
    rt, sent = make(tmp_path, monkeypatch)
    rt.log.append("question", req_id="q1", questions=QUESTIONS)
    rt.log.append("resolved", req_id="q1", outcome=closed_as)
    answers = [{"selected": [0]}, {"selected": [], "text": "after the close"}]

    assert asyncio.run(rt.answer_expired_question("q1", answers)) is True
    assert len(sent) == 1
    assert "Scope?" in sent[0] and "Both" in sent[0]
    assert "When?" in sent[0] and "after the close" in sent[0]
    assert outcomes("q1")[-1] == "Both | after the close"
    assert not chatlog.open_requests("demo-chat")

    assert asyncio.run(rt.answer_expired_question("q1", answers)) is False   # second tap
    assert len(sent) == 1


def test_only_expired_questions(tmp_path, monkeypatch):
    rt, sent = make(tmp_path, monkeypatch)
    rt.log.append("question", req_id="open", questions=QUESTIONS)                # still pending
    rt.log.append("question", req_id="done", questions=QUESTIONS)
    rt.log.append("resolved", req_id="done", outcome="Both | Later")             # answered in time
    rt.log.append("permission", req_id="perm", tool="Bash")
    rt.log.append("resolved", req_id="perm", outcome=runtime.OUTCOME_NO_ANSWER)  # not a question
    rt.log.append("question", req_id="empty", questions=QUESTIONS)
    rt.log.append("resolved", req_id="empty", outcome=runtime.OUTCOME_NO_ANSWER)
    for req, answers in [("open", [{"selected": [0]}]), ("done", [{"selected": [0]}]),
                         ("perm", [{"selected": [0]}]), ("missing", [{"selected": [0]}]),
                         ("empty", [{"selected": []}, {"selected": [9]}])]:
        assert asyncio.run(rt.answer_expired_question(req, answers)) is False, req
    assert sent == []
