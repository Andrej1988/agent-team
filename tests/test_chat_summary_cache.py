"""The channel list caches what it reads from a transcript."""

from agent_team import projects
from agent_team.chat import log as chatlog, web


def test_summary_follows_log_read_marker_and_deletes(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    web._log_cache.clear()
    log = chatlog.ChannelLog("demo")
    log.append("assistant", text="eins")
    assert web._log_state("demo")["unread"] == 1
    log.append("assistant", text="zwei")
    state = web._log_state("demo")
    assert (state["unread"], state["preview"]) == (2, "zwei")
    chatlog.mark_read("demo", 1)
    assert web._log_state("demo")["unread"] == 1
    (chatlog.channel_dir("demo") / "deleted.json").write_text("[2]")
    assert web._log_state("demo")["preview"] == "eins"


def test_unchanged_log_is_not_read_again(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    web._log_cache.clear()
    chatlog.ChannelLog("demo").append("assistant", text="eins")
    first = web._log_state("demo")
    monkeypatch.setattr(chatlog, "iter_tail", lambda *a, **k: (_ for _ in ()).throw(AssertionError("re-read")))
    assert web._log_state("demo") == first
