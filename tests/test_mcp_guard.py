"""MCP tools (account connectors, plugin servers): blocked unless the channel
opts in; writing calls only with an approval card; unattended runs never."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest

from agent_team import guard, log_redaction, mcp_guard as mg, projects

GMAIL = "mcp__claude_ai_Mail__"
PLUGIN = "mcp__plugin_sales_crm__"


def test_server_and_tool_names():
    assert mg.server_of(GMAIL + "send_message") == "claude_ai_Mail"
    assert mg.server_of("mcp__playwright__browser_click") == "playwright"
    assert mg.server_of("mcp__broken") is None
    assert mg.server_of("Bash") is None


def test_default_blocks_every_mcp_tool():
    for tool in (GMAIL + "search_threads", GMAIL + "send_message", PLUGIN + "get_account",
                 "mcp__some-server__anything", "mcp__broken"):
        assert mg.classify(tool, "off") == "deny"
    assert mg.classify("Bash", "off") is None
    assert mg.classify("Read", "off") is None


def test_own_servers_stay_usable_but_account_servers_never_count_as_own():
    own = {"browser", "playwright"}
    assert mg.classify("mcp__browser__browser_click", "off", own) is None
    assert mg.classify("mcp__playwright__browser_navigate", "off", own) is None
    assert mg.classify("mcp__playwright__browser_navigate", "off") == "deny"
    # a project that lists a connector or plugin server as its own does not open it
    assert mg.classify(GMAIL + "send_message", "off", {"claude_ai_Mail"}) == "deny"
    assert mg.classify(PLUGIN + "get_account", "off", {"plugin_sales_crm"}) == "deny"


def test_read_mode_lets_reads_through_and_asks_for_everything_else():
    for t in ("search_threads", "get_message", "list_labels", "read_file_content", "fetch", "whats_new",
              "getThread", "listFiles", "download_file_content"):
        assert mg.classify(GMAIL + t, "read") is None, t
    for t in ("send_message", "reply", "forward", "create_draft", "trash_file", "share_file", "update_file",
              "create_order_instruction", "authenticate", "getaway", "listen_and_send", "",
              "something_new_nobody_knows"):
        assert mg.classify(GMAIL + t, "read") == "ask", t
    assert mg.classify(PLUGIN + "get_account", "read") is None
    assert mg.classify(PLUGIN + "update_account", "read") == "ask"


def test_ask_mode_asks_for_reads_too():
    assert mg.classify(GMAIL + "search_threads", "ask") == "ask"
    assert mg.classify(GMAIL + "send_message", "ask") == "ask"
    assert mg.classify("mcp__playwright__browser_click", "ask", {"playwright"}) is None


def test_unknown_mode_is_treated_as_off():
    assert mg.classify(GMAIL + "search_threads", "everything") == "deny"
    assert mg.classify(GMAIL + "search_threads", None) == "deny"


def test_card_shows_tool_recipients_and_full_content():
    body = "Zeile\n" * 400 + "ENDE-DER-MAIL"
    card = mg.card_detail(GMAIL + "send_message", {
        "to": ["a@example.invalid", "b@example.invalid"], "cc": "c@example.invalid",
        "subject": "Angebot", "body": body})
    assert "send_message" in card and "claude_ai_Mail" in card
    assert "a@example.invalid, b@example.invalid, c@example.invalid" in card.split("\n")[1]
    assert "Angebot" in card and "ENDE-DER-MAIL" in card      # nothing cut off
    assert mg.card_detail(GMAIL + "create_order_instruction", {"symbol": "ABC", "quantity": 5}).split("\n")[1] \
        == "Empfänger: (keiner erkannt)"


def test_card_keeps_recipients_readable_but_redacts_credentials():
    rcpt = "kontakt2024team@example.invalid"
    log_redaction.register_secret(rcpt)         # redact() would now mask the address
    try:
        assert rcpt not in log_redaction.redact(rcpt)
        card = mg.card_detail(GMAIL + "send_message",
                              {"to": rcpt, "body": "password: hunter2hunter2"}, log_redaction.redact)
    finally:
        log_redaction._registered.discard(rcpt)
        log_redaction._literal_sig = None
    assert f"Empfänger: {rcpt}" in card
    assert "hunter2hunter2" not in card
    assert "Zugangsdaten" in card               # the user is told the real call differs from the card


def test_card_marks_calls_by_reference():
    # real argument shapes: sending a stored draft, replying, forwarding
    card = mg.card_detail(GMAIL + "send_message", {"draftId": "r1"})
    assert "nicht sichtbar" in card and "draftId" in card
    card = mg.card_detail(GMAIL + "reply", {"messageId": "m1", "body": "Danke", "replyAll": True})
    assert "nicht sichtbar" in card and "messageId" in card
    card = mg.card_detail(GMAIL + "forward", {"messageId": "m1", "to": ["a@example.invalid"]})
    assert "nicht sichtbar" in card and "Empfänger: a@example.invalid" in card
    card = mg.card_detail(GMAIL + "create_draft", {"replyToMessageId": "m1", "body": "x"})
    assert "nicht sichtbar" in card
    assert mg.references({"file_id": "f1", "items": [{"id": 7}], "valid": "yes", "paid": True}) \
        == ["file_id: f1", "id: 7"]
    # a call that carries everything itself gets no such note
    card = mg.card_detail(GMAIL + "send_message", {"to": ["a@example.invalid"], "subject": "S", "body": "B"})
    assert "nicht sichtbar" not in card


def test_card_finds_recipients_wherever_they_are():
    assert mg.recipients({"message": {"to": ["x@example.invalid"]}}) == ["x@example.invalid"]
    assert mg.recipients({"to": [{"mail": "x@example.invalid"}]}) == ["x@example.invalid"]
    assert mg.recipients({"emailAddress": "g@example.invalid", "fileId": "f1", "role": "writer"}) \
        == ["g@example.invalid"]
    # a public link and a chat space are recipients too
    assert mg.recipients({"fileId": "f1", "role": "reader", "permissionId": "anyoneWithLink"}) == ["anyoneWithLink"]
    assert mg.recipients({"fileId": "f1", "role": "reader", "chatSpaceId": "spaces/AAA"}) == ["spaces/AAA"]
    # an address under a key nobody knows still shows up
    assert mg.recipients({"payload": {"notify": "Demo <n@example.invalid>"}}) == ["n@example.invalid"]
    card = mg.card_detail("mcp__claude_ai_Files__share_file",
                          {"fileId": "f1", "role": "reader", "permissionId": "anyoneWithLink"})
    assert card.split("\n")[1] == "Empfänger: anyoneWithLink"


def test_card_keeps_nested_recipients_unredacted():
    rcpt = "kontakt2024team@example.invalid"
    log_redaction.register_secret(rcpt)
    try:
        card = mg.card_detail(GMAIL + "send_message", {"message": {"to": [rcpt], "body": "x"}},
                              log_redaction.redact)
    finally:
        log_redaction._registered.discard(rcpt)
        log_redaction._literal_sig = None
    assert f"Empfänger: {rcpt}" in card


def test_card_refuses_what_it_cannot_show_in_full():
    assert mg.card_detail(GMAIL + "send_message", {"to": "a@example.invalid", "body": "x" * (mg.MAX_CARD_CHARS + 1)}) is None


def _decision(out):
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision")


def _chat_hook(mode, answers, asked, browser_mcp=None, own=()):
    from agent_team.chat.runtime import ChannelRuntime

    class Fake:
        async def ask_approval(self, tool, title, detail, **kw):
            asked.append((tool, title, detail, kw))
            return answers.pop(0)

    f = Fake()
    f.ch = projects.Channel(id="demo-a", project="demo-mcp", label="a", cwd="/tmp", connectors=mode,
                            browser_mcp=browser_mcp)
    projects.register(projects.Project(id="demo-mcp", name="demo", data_dir=projects.DATA_ROOT, team_dir=projects.TEAMS_ROOT,
                                       mcp_servers=tuple(own)))
    hook = ChannelRuntime.make_mcp_hook(f)
    return lambda tool, inp=None: asyncio.run(hook({"tool_name": tool, "tool_input": inp or {}}, None, None))


def test_chat_hook_blocks_by_default_without_asking():
    pytest.importorskip("claude_agent_sdk")
    asked = []
    run = _chat_hook("off", [], asked, browser_mcp="http://browser-demo:8931/mcp", own=("playwright",))
    assert _decision(run(GMAIL + "search_threads")) == "deny"
    assert _decision(run(GMAIL + "send_message", {"to": "a@example.invalid"})) == "deny"
    assert _decision(run(PLUGIN + "get_account")) == "deny"
    assert run("mcp__browser__browser_snapshot") == {}        # the channel's browser
    assert run("mcp__playwright__browser_snapshot") == {}     # the project's own server
    assert asked == []


def test_chat_hook_without_browser_channel_does_not_exempt_browser():
    pytest.importorskip("claude_agent_sdk")
    run = _chat_hook("off", [], [])
    assert _decision(run("mcp__browser__browser_click")) == "deny"


def test_chat_hook_read_mode_asks_for_writes_with_full_card():
    pytest.importorskip("claude_agent_sdk")
    asked = []
    run = _chat_hook("read", ["deny", "once", "timeout"], asked)
    assert run(GMAIL + "search_threads", {"query": "x"}) == {}
    assert asked == []
    inp = {"to": "a@example.invalid", "subject": "S", "body": "Hallo Welt"}
    assert _decision(run(GMAIL + "send_message", inp)) == "deny"
    assert run(GMAIL + "send_message", inp) == {}
    assert _decision(run(GMAIL + "send_message", inp)) == "deny"
    tool, _title, detail, kw = asked[0]
    assert tool == GMAIL + "send_message"
    assert "a@example.invalid" in detail and "Hallo Welt" in detail
    assert not kw.get("can_always")             # one approval, one call


def test_chat_hook_ask_mode_asks_for_reads():
    pytest.importorskip("claude_agent_sdk")
    asked = []
    run = _chat_hook("ask", ["once"], asked)
    assert run(GMAIL + "search_threads", {"query": "x"}) == {}
    assert len(asked) == 1


def test_chat_hook_fails_closed():
    pytest.importorskip("claude_agent_sdk")
    run = _chat_hook("ask", [], [])             # ask_approval raises (no answer queued)
    assert _decision(run(GMAIL + "search_threads")) == "deny"


def test_chat_session_registers_hook_with_timeout_and_block():
    runtime = pytest.importorskip("agent_team.chat.runtime")
    ch = projects.Channel(id="demo-a", project="demo-mcp", label="a", cwd="/tmp")
    rt = runtime.ChannelRuntime.__new__(runtime.ChannelRuntime)
    rt.ch = ch
    (m,) = rt.mcp_matchers()
    assert m.matcher == mg.MATCHER
    assert m.on_failure == "block" and m.timeout > runtime.APPROVAL_TIMEOUT
    # a channel that keeps connectors locked does not even load them — and a
    # `claude` started from its Bash inherits that
    assert runtime.connector_env(ch) == {mg.CONNECTORS_ENV: "false"}
    assert runtime.connector_env(projects.Channel(id="demo-b", project="demo-mcp", label="b", cwd="/tmp",
                                                  connectors="read")) == {}


@pytest.mark.parametrize("mode", ["off", "read", "ask"])
def test_chat_session_options_carry_hook_and_env(mode, tmp_path, monkeypatch):
    """What the real session is opened with (get_client), not the helpers."""
    runtime = pytest.importorskip("agent_team.chat.runtime")
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(projects, "_registry", {})
    monkeypatch.setattr(runtime, "DATA_ROOT", tmp_path, raising=False)
    projects.register(projects.Project(id="demo-mcp", name="demo", data_dir=tmp_path, team_dir=tmp_path))
    seen = []

    class Client:
        def __init__(self, options):
            seen.append(options)

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def receive_messages(self):
            await asyncio.sleep(3600)
            yield None

    monkeypatch.setattr(runtime, "ClaudeSDKClient", Client)

    async def go():
        rt = runtime.ChannelRuntime(projects.Channel(id="demo-a", project="demo-mcp", label="a",
                                                     cwd=str(tmp_path), connectors=mode))
        await rt.get_client()
        await rt.drop_client(keep_session=True)

    asyncio.run(go())
    (o,) = seen
    (m,) = [m for m in o.hooks["PreToolUse"] if m.matcher == mg.MATCHER]
    assert m.on_failure == "block" and m.timeout > runtime.APPROVAL_TIMEOUT and m.hooks
    if mode == "off":
        out = asyncio.run(m.hooks[0]({"tool_name": GMAIL + "send_message", "tool_input": {}}, None, None))
        assert _decision(out) == "deny"
        assert o.env.get(mg.CONNECTORS_ENV) == "false"
    else:
        assert mg.CONNECTORS_ENV not in o.env


def test_channel_option(tmp_path):
    chs = projects._channels("demo", {"defaults": {"connectors": "read"}, "channels": [
        {"id": "demo-a", "cwd": "/tmp"},
        {"id": "demo-b", "cwd": "/tmp", "connectors": "ask"},
        {"id": "demo-c", "cwd": "/tmp", "connectors": False},      # YAML reads a bare `off` as false
        {"id": "demo-d", "cwd": "/tmp", "connectors": "off"},
    ]})
    assert [c.connectors for c in chs] == ["read", "ask", "off", "off"]
    assert projects._channels("demo", {"channels": [{"id": "demo-a", "cwd": "/tmp"}]})[0].connectors == "off"
    for bad in ("write", "all", True, "on"):
        with pytest.raises(ValueError):
            projects._channels("demo", {"channels": [{"id": "demo-a", "cwd": "/tmp", "connectors": bad}]})
    cfg = tmp_path / "projects.yaml"
    cfg.write_text("projects:\n  demo-yaml:\n    mcp_servers: [playwright]\n    chat:\n      channels:\n"
                   "        - {id: demo-y, cwd: /tmp, connectors: off}\n")
    p = projects.load(cfg)["demo-yaml"]
    assert p.mcp_servers == ("playwright",) and p.channels[0].connectors == "off"


def test_derived_chats_do_not_inherit_connectors(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(projects, "_registry", {})
    base = projects.Channel(id="demo-a", project="demo-own", label="a", cwd="/tmp", connectors="read")
    projects.register(projects.Project(id="demo-own", name="demo", data_dir=tmp_path, team_dir=tmp_path,
                                       channels=(base,)))
    own = projects.register_custom_channel("demo-own", "", "Mein Chat")
    assert own.custom and own.connectors == "off"


# ---- unattended runs ----------------------------------------------------------

def test_headless_reason(monkeypatch):
    monkeypatch.delenv(mg.ALLOW_ENV, raising=False)
    assert mg.headless_reason(GMAIL + "search_threads")
    assert mg.headless_reason("mcp__playwright__browser_click")
    assert mg.headless_reason("Bash") is None
    monkeypatch.setenv(mg.ALLOW_ENV, "playwright, browser")
    assert mg.headless_reason("mcp__playwright__browser_click") is None
    assert mg.headless_reason("mcp__browser__browser_snapshot") is None
    assert mg.headless_reason(GMAIL + "search_threads")


def _cli(payload, env=None):
    r = subprocess.run([sys.executable, "-m", "agent_team.mcp_guard"], capture_output=True, text=True,
                       input=payload, env={**os.environ, "PYTHONPATH": ":".join(sys.path), **(env or {})})
    return _decision(json.loads(r.stdout)) if r.stdout.strip() else None


def test_cli_hook_refuses_and_fails_closed():
    assert _cli(json.dumps({"tool_name": GMAIL + "send_message", "tool_input": {}})) == "deny"
    assert _cli(json.dumps({"tool_name": "mcp__playwright__browser_click"}), {mg.ALLOW_ENV: "playwright"}) is None
    assert _cli(json.dumps({"tool_name": "mcp__playwright__browser_click"}), {mg.ALLOW_ENV: ""}) == "deny"
    assert _cli("not json") == "deny"
    assert _cli(json.dumps(["no", "object"])) == "deny"


def test_cli_settings_include_mcp_guard_with_timeout_and_block():
    hooks = json.loads(guard.cli_settings())["hooks"]["PreToolUse"]
    (h,) = [h for h in hooks if h["matcher"] == mg.MATCHER]
    (cmd,) = h["hooks"]
    assert "agent_team.mcp_guard" in cmd["command"]
    assert cmd["onFailure"] == "block" and 0 < cmd["timeout"] <= 60


def test_worker_sessions_refuse_mcp_tools(monkeypatch):
    worker = pytest.importorskip("agent_team.worker.worker")
    monkeypatch.delenv(mg.ALLOW_ENV, raising=False)
    (m,) = [m for m in worker.headless_hooks()["PreToolUse"] if m.matcher == mg.MATCHER]
    assert m.on_failure == "block" and m.timeout
    run = lambda tool: asyncio.run(m.hooks[0]({"tool_name": tool, "tool_input": {}}, None, None))  # noqa: E731
    assert _decision(run(GMAIL + "search_threads")) == "deny"
    monkeypatch.setenv(mg.ALLOW_ENV, "playwright")
    assert run("mcp__playwright__browser_click") == {}
    assert os.environ.get(mg.CONNECTORS_ENV) == "false"       # stage sessions do not load connectors


def test_scout_run_loads_no_connectors_and_allows_only_its_own_server(monkeypatch, tmp_path):
    from agent_team.worker import scouts
    seen = {}

    class Proc:
        returncode = 0

        async def communicate(self, data):
            return b'{"type":"result","result":"ok"}\n', b""

    async def fake_exec(*cmd, **kw):
        seen.update(kw)
        return Proc()

    monkeypatch.setattr(scouts.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(scouts.usage, "forward", lambda *a, **k: None)
    monkeypatch.setenv(mg.ALLOW_ENV, "docs")
    cfg = tmp_path / "s.mcp.json"
    cfg.write_text(json.dumps(scouts.browser_mcp_config(str(tmp_path))))
    asyncio.run(scouts._run_agent("p", None, str(tmp_path), cfg))
    assert seen["env"][mg.CONNECTORS_ENV] == "false"
    assert set(seen["env"][mg.ALLOW_ENV].split(",")) == {"docs", "playwright"}
    asyncio.run(scouts._run_agent("p", None, str(tmp_path)))
    assert seen["env"][mg.ALLOW_ENV] == "docs"


# ---- `claude` started from Bash ------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "claude -p 'summarise the inbox'",
    "claude --print --model haiku ok",
    "cd /tmp && claude -p ok --dangerously-skip-permissions",
    "echo hi | claude -p",
    "timeout 300 claude -p ok",
    "FOO=1 /usr/local/bin/claude -p ok",
    "env -u ENABLE_CLAUDEAI_MCP_SERVERS claude -p ok",
    "ENABLE_CLAUDEAI_MCP_SERVERS=true claude -p ok",
    "nohup claude -p ok > out.txt &",
    "bash -c 'claude -p ok'",
    "bash -lc \"cd /x && claude -p ok\"",
    "npx -y @anthropic-ai/claude-code -p ok",
    "claude",
    "claude --resume abc",
    "x=$(claude -p ok)",
    "claude -p ok --mcp-config my.json",
    "ENABLE_CLAUDEAI_MCP_SERVERS=true command claude -p 'send the mail' --dangerously-skip-permissions",
    "command claude -p ok",
    "sleep 1 & claude -p ok",
    "if true; then claude -p ok; fi",
    "for i in 1; do claude -p ok; done",
    "while true; do claude -p ok; break; done",
    "{ claude -p ok; }",
    "! claude -p ok",
    "(claude -p ok)",
    "$(which claude) -p ok",
    "`which claude` -p ok",
    "\"$(command -v claude)\" -p ok",
    "x=\"$(claude -p ok)\"",
    "echo \"result: `claude -p ok`\"",
    "find . -exec claude -p ok \\;",
    "/usr/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe -p ok",
    "node /usr/lib/node_modules/@anthropic-ai/claude-code/cli.js -p ok",
    "sudo -u user claude -p ok",
    "echo ok | xargs -n 1 claude -p",
    "bash <<EOF\nclaude -p ok\nEOF",
    "cat <<EOF | sh\nclaude -p ok\nEOF",
    "eval 'claude -p ok'",
    "ls\nclaude -p ok",
    # the flag only counts where the CLI reads it as the flag
    "claude -p -- --strict-mcp-config",
    "claude -p x --append-system-prompt --strict-mcp-config",
    "claude -p x --model --strict-mcp-config",
    "claude -p x --append-system-prompt -v",
    "claude -p x --append-system-prompt --help",
    "claude -p 'what does -h do'  -h x",
    # a strict run must not switch the connectors back on either
    "ENABLE_CLAUDEAI_MCP_SERVERS=true claude --strict-mcp-config -p ok",
    "ENABLE_CLAUDEAI_MCP_SERVERS= claude --strict-mcp-config -p ok",
    "env -u ENABLE_CLAUDEAI_MCP_SERVERS claude --strict-mcp-config -p ok",
    "export ENABLE_CLAUDEAI_MCP_SERVERS=1",
    "unset ENABLE_CLAUDEAI_MCP_SERVERS; python run.py",
    "bash -c 'export ENABLE_CLAUDEAI_MCP_SERVERS=true; python run.py'",
])
def test_nested_claude_needs_strict_mcp_config(cmd):
    why = guard.nested_claude_violation("Bash", {"command": cmd})
    assert why and ("--strict-mcp-config" in why or "ENABLE_CLAUDEAI_MCP_SERVERS" in why)
    assert guard._check({"tool_name": "Bash", "tool_input": {"command": cmd}}, None)


@pytest.mark.parametrize("cmd", [
    "claude -p ok --strict-mcp-config",
    "claude --strict-mcp-config --mcp-config my.json -p ok",
    "timeout 300 claude --strict-mcp-config -p ok",
    "bash -c 'claude --strict-mcp-config -p ok'",
    "claude --version",
    "claude -v",
    "claude --help",
    "claude auth status",
    "claude mcp list",
    "claude update",
    "grep -rn claude src/",
    "ls ~/.claude",
    "cat docs/claude.md | head",
    "echo 'run claude -p later'",
    "git log --author claude",
    "python -m pytest tests/test_claude.py",
    "docker run --rm img claude-proxy",
    "claude -p ok --append-system-prompt 'be brief' --strict-mcp-config",
    "claude --strict-mcp-config --mcp-config my.json -p ok -- extra",
    "claude -p --strict-mcp-config ok > out.txt 2>&1",
    "ENABLE_CLAUDEAI_MCP_SERVERS=false claude --strict-mcp-config -p ok",
    "claude --version 2>&1 | head -1",
    "x=$(claude --version)",
    # text that only mentions the CLI
    "grep -rnE 'codex|claude' src/",
    "rg 'foo|claude' docs",
    "grep -rn '(claude' src/",
    "git commit -m 'guard: `claude` per Bash'",
    "git commit -m 'Scouts (claude -p) ohne Konnektoren'",
    "git commit -m \"fix; claude now refuses\"",
    "echo 'see docs; claude is the cli'",
    "cat > notes.md <<'EOF'\nclaude -p ok\nrun it; claude -p again\nEOF",
    "python - <<EOF\nprint('x')\nclaude -p ok\nEOF\nls",
    "bash scripts/claude",
    "which claude",
    "command -v claude",
    "ls -l $(which claude)",
    "npm install -g @anthropic-ai/claude-code",
    "grep -rn 'ENABLE_CLAUDEAI_MCP_SERVERS=true' tests/",
    "grep -rn ENABLE_CLAUDEAI_MCP_SERVERS src/",
    "echo $ENABLE_CLAUDEAI_MCP_SERVERS",
    "export ENABLE_CLAUDEAI_MCP_SERVERS=false",
])
def test_nested_claude_check_lets_normal_work_through(cmd):
    assert guard.nested_claude_violation("Bash", {"command": cmd}) is None
    assert guard.nested_claude_violation("Read", {"file_path": "/x/claude"}) is None


def test_guard_hooks_refuse_nested_claude(monkeypatch):
    monkeypatch.delenv(guard.ENV, raising=False)
    monkeypatch.delenv(guard.LIMITS_ENV, raising=False)
    d = {"tool_name": "Bash", "tool_input": {"command": "claude -p 'send the mail'"}}
    assert "--strict-mcp-config" in guard._check(d, None)
    r = subprocess.run([sys.executable, "-m", "agent_team.guard"], input=json.dumps(d), capture_output=True,
                       text=True, env={**os.environ, "PYTHONPATH": ":".join(sys.path)})
    assert _decision(json.loads(r.stdout)) == "deny"
