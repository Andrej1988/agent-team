"""Guard for MCP tools (``mcp__*``).

A session logged in with the user's account gets the account's connectors
(mail, files, broker, …) and the MCP servers of installed plugins as tools.
In ``bypassPermissions`` nothing asks before such a call, so a chat or task
agent could send mail or place an order on its own. Default: every MCP tool
is refused. Exempt are only the servers the deployment names as its own: the
channel's persistent browser (``browser_mcp``, guarded by browser_guard.py)
and the project's servers (``mcp_servers`` in projects.yaml, e.g. the
``playwright`` of its ``.mcp.json``; unattended runs: env ``AT_MCP_SERVERS``).
Account and plugin servers never count as own, whatever the config says.

Per chat channel (``connectors`` in projects.yaml):

* ``off``  (default) — refused;
* ``read`` — reading calls pass, everything else shows an approval card;
* ``ask``  — every call shows an approval card.

What reads is decided by the tool's name (``get_…``, ``list_…``, ``search_…``);
a name the list does not know counts as writing. The card shows tool,
recipients and the whole content; a call that points at stored data (a
draft, a message, a file) says so, because that content is not in the call.
One approval covers one call.

- chat: a PreToolUse hook (``chat/runtime.py``), fails closed;
- unattended runs (task stages, scouts, ``claude -p``): always refused —
  ``python -m agent_team.mcp_guard`` is the same check as a command hook.

Channels in ``off`` and unattended runs also set
``ENABLE_CLAUDEAI_MCP_SERVERS=false``, so the connectors are not loaded at
all. A hook is a tripwire, not a sandbox: an agent with a shell and the
account's login file can reach the connectors without Claude Code. The hard
stop is a login that cannot use them (docs/DOCKER.md).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from typing import Callable, Iterable, Optional

MATCHER = r"mcp__.*"
PREFIX = "mcp__"
MODES = ("off", "read", "ask")
# Claude Code: "false" = do not fetch the account's connectors.
CONNECTORS_ENV = "ENABLE_CLAUDEAI_MCP_SERVERS"
# Unattended runs: comma-separated names of the project's own MCP servers.
ALLOW_ENV = "AT_MCP_SERVERS"
# Seconds the command hook may take (it only reads its input).
HOOK_TIMEOUT_S = 30
# A call the card cannot show in full is refused, not cut.
MAX_CARD_CHARS = 100_000

# Account connectors and plugin servers (tool names mcp__claude_ai_<name>__…,
# mcp__plugin_<plugin>_<server>__…).
_ACCOUNT = ("claude_ai_", "plugin_")
_READ = re.compile(r"^(?:get|list|search|read|fetch|find|query|describe|lookup|download|preview|view|whats_new)"
                   r"(?=$|[_A-Z-])")
_RECIPIENT_KEYS = {"to", "cc", "bcc", "recipient", "recipients", "email", "emails", "emailaddress",
                   "emailaddresses", "mail", "attendees", "invitees", "sharewith", "user", "users", "channel",
                   "permissionid", "chatspaceid"}
_ADDRESS = re.compile(r"[\w.+%-]+@[\w-]+(?:\.[\w-]+)+")
_REFERENCE = re.compile(r"(?:^|[a-z0-9])I[Dd]s?$|(?:^|[_-])ids?$")        # draftId, file_id, id
# Longest string searched for addresses outside the recipient fields (not a mail body).
_ADDRESS_FIELD_MAX = 200


def server_of(tool: str) -> Optional[str]:
    """``mcp__<server>__<tool>`` -> server, or None for anything else."""
    if not tool.startswith(PREFIX):
        return None
    server, sep, _ = tool[len(PREFIX):].partition("__")
    return server if sep and server else None


def _tool_of(tool: str) -> str:
    return tool[len(PREFIX):].partition("__")[2]


def norm(name: str) -> str:
    """A configured server name as it appears in tool names."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(name).strip())


def env_servers(raw: Optional[str] = None) -> frozenset[str]:
    raw = os.environ.get(ALLOW_ENV, "") if raw is None else raw
    return frozenset(norm(n) for n in raw.split(",") if n.strip())


def is_read(tool: str) -> bool:
    return bool(_READ.match(_tool_of(tool)))


def classify(tool: str, mode: Optional[str], own: Iterable[str] = ()) -> Optional[str]:
    """None (not an MCP tool, or an own server) | "deny" | "ask"."""
    if not tool.startswith(PREFIX):
        return None
    server = server_of(tool)
    if server and not server.startswith(_ACCOUNT) and server in set(own):
        return None
    if mode == "read":
        return None if server and is_read(tool) else "ask"
    return "ask" if mode == "ask" else "deny"


def _key(k) -> str:
    return re.sub(r"[^a-z]", "", str(k).lower())


def _strings(v) -> list[str]:
    if isinstance(v, dict):
        return [s for x in v.values() for s in _strings(x)]
    if isinstance(v, (list, tuple)):
        return [s for x in v for s in _strings(x)]
    return [str(v)] if isinstance(v, (str, int, float)) and not isinstance(v, bool) and v != "" else []


def recipients(inp) -> list[str]:
    """Where the call sends something: every value of a recipient field at
    any depth, and every address in a short string anywhere else."""
    out: list[str] = []

    def walk(v, hit: bool) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, hit or _key(k) in _RECIPIENT_KEYS)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x, hit)
        else:
            for s in _strings(v):
                found = [s] if hit else _ADDRESS.findall(s) if len(s) <= _ADDRESS_FIELD_MAX else []
                out.extend(r for r in found if r not in out)

    walk(inp or {}, False)
    return out


def references(inp) -> list[str]:
    """Arguments that point at stored data (``draftId``, ``messageId``,
    ``fileId``): what they stand for is not part of the call."""
    out: list[str] = []

    def walk(v) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                if _REFERENCE.search(str(k)) and _key(k) not in _RECIPIENT_KEYS and _strings(x):
                    out.append(f"{k}: {', '.join(_strings(x))}")
                else:
                    walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)

    walk(inp or {})
    return out


def card_detail(tool: str, inp: dict, redact: Optional[Callable[[str], str]] = None) -> Optional[str]:
    """Text of the approval card: tool, recipients, the whole content, and a
    warning when the call points at stored data the card cannot show. The
    recipients stay unredacted (the user must see where it goes); the content
    goes through ``redact`` (the card is stored in the chat log). None when
    the call is too large to show in full."""
    lines = []
    for k, v in (inp or {}).items():
        text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=1)
        lines.append(f"{k}:\n{text}" if "\n" in text else f"{k}: {text}")
    content = "\n".join(lines)
    if len(content) > MAX_CARD_CHARS:
        return None
    shown = redact(content) if redact else content
    head = [f"Werkzeug: {_tool_of(tool) or tool} (Server {server_of(tool) or '?'})",
            "Empfänger: " + (", ".join(recipients(inp)) or "(keiner erkannt)")]
    refs = references(inp)
    if refs:
        head.append(f"Achtung: Der Aufruf verweist auf vorhandene Daten ({'; '.join(refs)}). Deren Inhalt, "
                    "Anhänge und Empfänger sind hier nicht sichtbar; sie können Teil dessen sein, was "
                    "gesendet, geteilt oder geändert wird.")
    if shown != content:
        head.append("Achtung: Der Inhalt enthält mutmaßlich Zugangsdaten. Hier sind sie geschwärzt, "
                    "der Aufruf würde sie ungeschwärzt übertragen.")
    return "\n".join(head) + "\n\nInhalt:\n" + (shown or "(leer)")


def deny_output(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def off_reason(tool: str) -> str:
    return (f"Blockiert: {tool} ist ein MCP-Werkzeug (Konnektor des Kontos, Plugin oder fremder Server) "
            "und in diesem Kanal gesperrt. Nicht auf anderem Weg versuchen. Braucht die Aufgabe es, "
            "sag dem Nutzer, dass er den Kanal dafür freischalten kann (`connectors` in projects.yaml).")


def headless_reason(tool: str, own: Optional[Iterable[str]] = None) -> Optional[str]:
    if classify(tool, "off", env_servers() if own is None else own) is None:
        return None
    return (f"Blockiert: {tool} ist ein MCP-Werkzeug (Konnektor des Kontos, Plugin oder fremder Server). "
            "In einem unbeaufsichtigten Lauf ist das nie erlaubt, weil niemand freigeben kann. "
            "Schlage es im Bericht vor.")


async def headless_hook(input_data: dict, tool_use_id, context) -> dict:
    """SDK PreToolUse hook for unattended sessions (task stages)."""
    why = headless_reason((input_data or {}).get("tool_name") or "")
    return deny_output(why) if why else {}


def headless_env(extra_servers: Iterable[str] = ()) -> dict[str, str]:
    """Env for an unattended ``claude`` run: no connectors, own servers named."""
    return {CONNECTORS_ENV: "false",
            ALLOW_ENV: ",".join(sorted(env_servers() | {norm(s) for s in extra_servers}))}


def cli_settings_hook() -> dict:
    """PreToolUse entry for a ``claude -p`` --settings JSON."""
    return {"matcher": MATCHER,
            "hooks": [{"type": "command", "command": f"{shlex.quote(sys.executable)} -m agent_team.mcp_guard",
                       "timeout": HOOK_TIMEOUT_S, "onFailure": "block"}]}


def main() -> None:
    try:
        d = json.load(sys.stdin)
        why = headless_reason(d.get("tool_name") or "")
    except Exception as e:  # fail closed: this hook only ever sees MCP tools
        why = f"Blockiert: Die Prüfung des MCP-Werkzeugs ist fehlgeschlagen ({type(e).__name__})."
    if why:
        print(json.dumps(deny_output(why)))


if __name__ == "__main__":
    main()
