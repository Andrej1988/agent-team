"""Deploy guard: agents never deploy, enforced as a PreToolUse hook.

Always on, without config: no `docker compose build/up` or `docker build`
from a worktree (``worktree_violation``) — see below for the configurable part.
Optional: memory limits for `docker run` (``DockerLimits``, env AT_DOCKER_LIMITS).

On the work laptop the deploy target (a mounted network share the WAR files
are copied to) is writable by the user, and the agents run with the user's
rights. A prompt rule is not enough, so every agent session — task stages,
planning, scouts, chats — gets a hook that refuses

* Write / Edit / MultiEdit / NotebookEdit on a file under a guarded path,
* Bash commands that name a guarded path,
* Maven runs that activate a guarded profile (``-Pdeploy``, ``-P a,deploy``,
  ``--activate-profiles=deploy``),
* Bash commands matching a configured regex (e.g. ``\\bmvn\\b.*\\bdeploy\\b``
  for the deploy goal or ``-Ddeploy.target=``).

Hooks run in every permission mode, ``bypassPermissions`` included. This is a
tripwire for the realistic accidents (wrong profile, copying the WAR), not a
sandbox: a script that computes the path at run time is not caught.

Config: env ``AT_DEPLOY_GUARD`` = JSON ``{"paths": [...], "profiles": [...],
"patterns": [...]}`` (set by agent_team.local from ``deploy_guard`` in
local.yaml). Unset or empty = no guard.

``python -m agent_team.guard`` is the same check as a Claude Code command
hook (reads the hook JSON on stdin) for the CLI-run scouts.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

ENV = "AT_DEPLOY_GUARD"
FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path",
              "NotebookEdit": "notebook_path"}
MATCHER = "Bash|Write|Edit|MultiEdit|NotebookEdit"
_MVN = re.compile(r"(^|[\s/;&|(])(mvn|mvnw|mvnd)(\.cmd)?(\s|$)")


@dataclass
class Guard:
    paths: list[str] = field(default_factory=list)
    profiles: list[str] = field(default_factory=list)
    patterns: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        forms: set[str] = set()
        for p in self.paths:
            raw = os.path.expanduser(str(p)).rstrip("/")
            if not raw:
                continue
            forms.add(raw)
            real = os.path.realpath(raw)
            forms.add(real)
            # macOS: /Volumes/x and /private/var/... spellings of one place
            if real.startswith("/private/"):
                forms.add(real[len("/private"):])
        self._paths = sorted(forms, key=len, reverse=True)
        self._profiles = {p.strip() for p in self.profiles if str(p).strip()}
        self._patterns = [re.compile(p) for p in self.patterns if str(p).strip()]

    def __bool__(self) -> bool:
        return bool(self._paths or self._profiles or self._patterns)

    # -- checks ---------------------------------------------------------------
    def _under(self, path: str) -> Optional[str]:
        p = os.path.expanduser(path)
        cands = {p.rstrip("/"), os.path.realpath(p)}
        for root in self._paths:
            for c in cands:
                if c == root or c.startswith(root + "/"):
                    return root
        return None

    def _bash(self, cmd: str) -> Optional[str]:
        for root in self._paths:
            if root in cmd:
                return f"der Befehl nennt den Deploy-Pfad {root}"
        if self._profiles and _MVN.search(cmd):
            hit = sorted(self._maven_profiles(cmd) & self._profiles)
            if hit:
                return f"Maven mit Deploy-Profil {', '.join(hit)}"
        for rx in self._patterns:
            if rx.search(cmd):
                return f"der Befehl passt auf die Sperrregel /{rx.pattern}/"
        return None

    @staticmethod
    def _maven_profiles(cmd: str) -> set[str]:
        try:
            toks = shlex.split(cmd, posix=True)
        except ValueError:
            toks = cmd.split()
        lists: list[str] = []
        for i, t in enumerate(toks):
            if t in ("-P", "--activate-profiles") and i + 1 < len(toks):
                lists.append(toks[i + 1])
            elif t.startswith("--activate-profiles="):
                lists.append(t.split("=", 1)[1])
            elif t.startswith("-P") and len(t) > 2 and not t.startswith("-Pl"):
                lists.append(t[2:])
        out = set()
        for lst in lists:
            for name in lst.split(","):
                name = name.strip()
                if name.startswith(("!", "-")):     # deactivated profile
                    continue
                name = name.lstrip("?+").strip()
                if name:
                    out.add(name)
        return out

    def violation(self, tool: str, tool_input: dict) -> Optional[str]:
        """German reason why the call is refused, or None."""
        if not self:
            return None
        tool_input = tool_input or {}
        if tool == "Bash":
            return self._bash(str(tool_input.get("command") or ""))
        key = FILE_TOOLS.get(tool)
        if key and tool_input.get(key):
            root = self._under(str(tool_input[key]))
            if root:
                return f"die Datei liegt im Deploy-Pfad {root}"
        return None


# Always on, no config: building or starting services from a worktree. An
# image built from a side branch silently reverts every fix that reached the
# live branch since the branch was cut. Throwaway stacks with their own
# project name (`-p task-62 …`) stay allowed: they cannot replace a service.
_COMPOSE_BUILD_UP = re.compile(
    r"\bdocker[\s-]+compose\b(?:(?!&&|\|\||;|\|).)*?\s(?:build|up)\b")
_COMPOSE_OWN_PROJECT = re.compile(r"\s(?:-p|--project-name)[\s=]+\S+")
_DOCKER_BUILD = re.compile(r"\bdocker\s+(?:buildx\s+)?build\b")
_WORKTREE = re.compile(r"(?:^|/)\.(?:task-)?worktrees(?:/|$)")
_BUILD_TAG = re.compile(r"(?:^|\s)(?:-t|--tag)(?:[\s=]+|(?=[^\s-]))(\S+)")


def _own_tags_only(part: str) -> bool:
    """`docker build` that names only explicit, non-latest tags
    (`-t img:experiment-1`): a side image next to the live one, it replaces
    nothing. No tag, or `:latest`, could be what a live service runs."""
    tags = [t.strip("'\"") for t in _BUILD_TAG.findall(part)]
    if not tags:
        return False
    for t in tags:
        name = t.rsplit("/", 1)[-1]
        if ":" not in name or name.split(":", 1)[1] in ("", "latest"):
            return False
    return True


def worktree_violation(tool: str, tool_input: dict, cwd: Optional[str] = None) -> Optional[str]:
    """German reason why a build/deploy from a worktree is refused, or None."""
    if tool != "Bash":
        return None
    cmd = str((tool_input or {}).get("command") or "")
    for part in re.split(r"&&|\|\||;|\n", cmd):
        builds = (_COMPOSE_BUILD_UP.search(" " + part) and not _COMPOSE_OWN_PROJECT.search(part)) \
            or (_DOCKER_BUILD.search(part) and not _own_tags_only(part))
        if not builds:
            continue
        where = [t for t in re.split(r"[\s=]+", cmd) if _WORKTREE.search(t)]
        if where or (cwd and _WORKTREE.search(cwd)):
            return (f"Bauen/Starten aus einem Arbeitsbaum ({(where or [cwd])[0]}). Ein Image aus einem "
                    "Nebenzweig macht Fixes rückgängig, die seitdem auf dem Hauptzweig gelandet sind. "
                    "Erst mergen (vorher den Hauptzweig in den Zweig holen, Tests), dann aus dem "
                    "Live-Ordner bauen. Erlaubt sind Wegwerf-Stacks mit eigenem `-p <name>` und "
                    "`docker build -t <image>:<eigenes-tag>` (nicht latest) — ein Neben-Image, das nichts ersetzt")
    return None


# Always on, no config: a `claude` session started from Bash. It would run
# without this session's hooks and load every MCP server of the account
# (connectors: mail, files, broker; plugin servers) — the way around
# mcp_guard.py. With `--strict-mcp-config` it loads only the servers passed
# with `--mcp-config`. Management commands (`claude --version`, `claude mcp
# list`) start no session. The command is read the way the shell reads it
# (quotes, operators, `$(…)`, here-documents), so text that only mentions the
# CLI — a grep pattern, a commit message — passes. A tripwire like the rest
# of this file: a script that starts the CLI or the SDK itself is not caught.
CONNECTORS_ENV = "ENABLE_CLAUDEAI_MCP_SERVERS"      # mcp_guard.CONNECTORS_ENV
_CLAUDE_NAMES = {"claude", "claude.exe"}
_CLAUDE_PKG = "@anthropic-ai/claude-code"
# commands that run the command named in their arguments
_CLAUDE_PREFIX = {"env", "exec", "command", "builtin", "nohup", "time", "setsid", "nice", "ionice", "stdbuf",
                  "timeout", "sudo", "doas", "xargs", "parallel", "watch", "flock", "npx", "bunx", "npm",
                  "pnpm", "yarn", "node", "bun"}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{"}
_EXEC_FLAGS = {"-exec", "-execdir", "-ok", "-okdir"}        # find
_ENV_CMDS = {"env", "export", "unset", "declare", "typeset", "readonly", "local"}
_CLAUDE_MANAGE = {"auth", "mcp", "plugin", "plugins", "update", "upgrade", "doctor", "install", "config",
                  "setup-token"}
_CLAUDE_INFO = {"--version", "-v", "--help", "-h"}
# options without a value: `--strict-mcp-config` right after one is the flag,
# after any other option it is that option's value
_CLAUDE_BOOL = {"-p", "--print", "-c", "--continue", "--verbose", "--bare", "--dangerously-skip-permissions",
                "--allow-dangerously-skip-permissions", "--no-session-persistence",
                "--include-partial-messages", "--disable-slash-commands"}
_SHELL_C = re.compile(r"^-[a-z]*c$")
_ASSIGN = re.compile(r"^\w+=")
# options, VAR=value, durations, variable names (`env -u VAR`)
_PREFIX_ARG = re.compile(r"^(?:-.*|\w+=.*|\d+(?:\.\d+)?[smhd]?|[A-Z_][A-Z0-9_]*)$")
_HEREDOC = re.compile(r"<<-?[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([^\s'\"<>|;&()]+))")
_MAX_NESTING = 6


class _Word(str):
    subs: tuple = ()        # the `$(…)` / backtick commands inside the word


def _lex(cmd: str) -> tuple[list[list[_Word]], list[str]]:
    """Split a shell command the way the shell does: the words of each simple
    command, and the commands nested in it (`$(…)`, backticks, here-documents
    fed to a shell). Text in quotes stays one word; other here-documents and
    redirection targets are dropped."""
    parts: list[list[_Word]] = []
    nested: list[str] = []
    cur: list[_Word] = []
    line: list[str] = []            # words of the current line (who reads a here-document?)
    pending: list[str] = []         # here-document delimiters of the current line
    buf: list[str] = []
    subs: list[str] = []
    inword = redir = False
    quote = ""
    i, n = 0, len(cmd)

    def endword() -> None:
        nonlocal buf, subs, inword, redir
        if inword:
            if not redir:
                w = _Word("".join(buf))
                w.subs = tuple(subs)
                cur.append(w)
                line.append(w)
            redir = False
        buf, subs, inword = [], [], False

    def endpart() -> None:
        nonlocal cur, redir
        endword()
        if cur:
            parts.append(cur)
        cur, redir = [], False

    while i < n:
        c = cmd[i]
        if quote == "'":
            if c == "'":
                quote = ""
            else:
                buf.append(c)
            i += 1
        elif c == "\\" and i + 1 < n:
            if cmd[i + 1] != "\n":
                if quote and cmd[i + 1] not in '$`"\\':
                    buf.append(c)
                buf.append(cmd[i + 1])
                inword = True
            i += 2
        elif c == "`" or cmd.startswith("$(", i):
            if c == "`":
                j = i + 1
                while j < n and cmd[j] != "`":
                    j += 2 if cmd[j] == "\\" else 1
                inner, i = cmd[i + 1:j], j + 1
            else:
                depth, j, q = 1, i + 2, ""
                while j < n and depth:
                    d = cmd[j]
                    if d == "\\":
                        j += 1
                    elif q:
                        q = "" if d == q else q
                    elif d in "'\"":
                        q = d
                    elif d in "()":
                        depth += 1 if d == "(" else -1
                    j += 1
                inner, i = cmd[i + 2:j - (0 if depth else 1)], j
            subs.append(inner)
            nested.append(inner)
            buf.append("$()")
            inword = True
        elif quote:
            if c == '"':
                quote = ""
            else:
                buf.append(c)
            i += 1
        elif c in "'\"":
            quote, inword = c, True
            i += 1
        elif c == "\n":
            endpart()
            i += 1
            feeds_shell = any(os.path.basename(w) in _SHELLS for w in line)
            for delim in pending:
                body = []
                while i < n:
                    e = cmd.find("\n", i)
                    e = n if e < 0 else e
                    text, i = cmd[i:e], min(e + 1, n)
                    if text.strip("\t") == delim:
                        break
                    body.append(text)
                if feeds_shell:
                    nested.append("\n".join(body))
            pending, line = [], []
        elif cmd.startswith("<<", i) and not cmd.startswith("<<<", i) and _HEREDOC.match(cmd, i):
            m = _HEREDOC.match(cmd, i)
            endword()
            pending.append(m.group(1) or m.group(2) or m.group(3))
            i = m.end()
        elif c in "<>":
            if inword and all(ch.isdigit() for ch in buf):      # 2>file
                buf, subs, inword = [], [], False
            endword()
            while i < n and cmd[i] in "<>&| \t":
                i += 1
            redir = True
        elif c in ";&|()":
            endpart()
            i += 1
        elif c in " \t":
            endword()
            i += 1
        else:
            buf.append(c)
            inword = True
            i += 1
    endpart()
    return parts, nested


def _is_claude(w: str) -> bool:
    return os.path.basename(w) in _CLAUDE_NAMES or _CLAUDE_PKG in w


def _part_calls(words: list[_Word], depth: int) -> tuple[list[list[str]], bool]:
    """([arguments of each `claude` this simple command starts], connectors switched back on)."""
    i = 0
    while i < len(words) and (words[i] in _KEYWORDS or _ASSIGN.match(words[i])):
        i += 1
    env_on = any(w.startswith(CONNECTORS_ENV + "=") and w != CONNECTORS_ENV + "=false" for w in words[:i]) \
        or (any(os.path.basename(w) in _ENV_CMDS for w in words)
            and any(CONNECTORS_ENV in w and w != CONNECTORS_ENV + "=false" for w in words))
    wrapped = False
    while i < len(words):
        w, rest = words[i], words[i + 1:]
        base = os.path.basename(w)
        if _is_claude(w) or any(_is_claude(x) for s in w.subs for p in _lex(s)[0] for x in p):
            return [list(rest)], env_on
        if base in _SHELLS or base == "eval":
            inner = " ".join(rest) if base == "eval" else \
                next((rest[k + 1] for k in range(len(rest) - 1) if _SHELL_C.match(rest[k])), "")
            calls, on = _scan(inner, depth + 1)
            return calls, env_on or on
        if base == "command" and rest[:1] in (["-v"], ["-V"]):          # only looks the name up
            break
        if base in _CLAUDE_PREFIX:
            wrapped = True
        elif not (wrapped and (_PREFIX_ARG.match(w)                     # `timeout 300`, `env A=b`
                               or words[i - 1].startswith("-") and "=" not in words[i - 1])):   # `sudo -u user`
            break
        i += 1
    for j in range(i, len(words)):
        if words[j] in _EXEC_FLAGS:
            calls, on = _part_calls(words[j + 1:], depth)
            return calls, env_on or on
    return [], env_on


def _scan(cmd: str, depth: int = 0) -> tuple[list[list[str]], bool]:
    calls: list[list[str]] = []
    env_on = False
    if depth > _MAX_NESTING:
        return calls, env_on
    parts, nested = _lex(cmd)
    for found, on in [_part_calls(p, depth) for p in parts] + [_scan(s, depth + 1) for s in nested]:
        calls += found
        env_on = env_on or on
    return calls, env_on


def _claude_run_ok(args: list[str]) -> bool:
    """No session (management, version, help), or one that loads only the
    servers named on its command line."""
    if args[:1] and args[0] in _CLAUDE_MANAGE or len(args) == 1 and args[0] in _CLAUDE_INFO:
        return True
    for i, a in enumerate(args):
        if a == "--":
            break
        if a == "--strict-mcp-config":
            prev = args[i - 1] if i else ""
            if not prev.startswith("-") or "=" in prev or prev in _CLAUDE_BOOL:
                return True
    return False


def nested_claude_violation(tool: str, tool_input: dict) -> Optional[str]:
    """German reason why a `claude` session started from Bash is refused, or None."""
    if tool != "Bash":
        return None
    calls, env_on = _scan(str((tool_input or {}).get("command") or ""))
    if env_on:
        return (f"der Befehl setzt oder löscht `{CONNECTORS_ENV}`. Die Variable hält die MCP-Server des "
                "Kontos (Konnektoren wie Mail, Dateien, Broker) aus dieser Sitzung und ihren Kindprozessen "
                "heraus; sie bleibt, wie sie ist")
    if not all(_claude_run_ok(args) for args in calls):
        return ("`claude` per Bash ohne `--strict-mcp-config`. Ein so gestarteter Lauf lädt die MCP-Server "
                "des Kontos (Konnektoren wie Mail, Dateien, Broker) ohne die Sperren dieser Sitzung. "
                "Starte ihn mit `claude --strict-mcp-config …` (als eigene Option, nicht hinter `--`); "
                "eigene Server gibst du mit `--mcp-config <datei>` dazu")
    return None


# Configurable: memory limits for containers the agents start themselves.
# 2026-11: three backtests started with a bare `docker run` took ~14 GB each
# and pushed the host into a global OOM. Env ``AT_DOCKER_LIMITS`` = JSON
# ``{"max_memory": "16g", "cgroup_parent": "agent-tasks.slice"}``: every
# `docker run` / `docker create` must set ``--memory`` (at most max_memory)
# and, if configured, ``--cgroup-parent`` to that slice (a shared cap for all
# agent containers together). Unset = no check. `docker compose run` is not
# checked: compose services carry their own limits.
LIMITS_ENV = "AT_DOCKER_LIMITS"
_RUN_BOOL_SHORT = set("diPqt")
_RUN_BOOL_LONG = {
    "--detach", "--rm", "--interactive", "--tty", "--init", "--privileged",
    "--publish-all", "--read-only", "--no-healthcheck", "--oom-kill-disable",
    "--quiet", "--disable-content-trust", "--sig-proxy", "--help",
}
_SIZE = re.compile(r"^(\d+(?:\.\d+)?)([kmgt]?)i?b?$", re.I)


def parse_size(val: str) -> Optional[int]:
    """Docker memory size ("512m", "16g", "1.5GB") in bytes, or None."""
    m = _SIZE.match(str(val).strip())
    if not m:
        return None
    mult = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}[m.group(2).lower()]
    return int(float(m.group(1)) * mult)


def _run_options(toks: list[str]) -> Optional[dict[str, str]]:
    """Options of the first `docker run|create` in toks ({flag: value}), or None."""
    for i, t in enumerate(toks):
        if os.path.basename(t) != "docker":
            continue
        rest = toks[i + 1:]
        if rest[:1] == ["container"]:
            rest = rest[1:]
        if rest[:1] not in (["run"], ["create"]):
            continue
        opts: dict[str, str] = {}
        j = 1
        while j < len(rest):
            a = rest[j]
            if a == "--" or not a.startswith("-") or a == "-":
                break                                   # image reached
            if a.startswith("--"):
                name, eq, val = a.partition("=")
                if not eq and name not in _RUN_BOOL_LONG:
                    val = rest[j + 1] if j + 1 < len(rest) else ""
                    j += 1
                opts[name] = val
            elif all(c in _RUN_BOOL_SHORT for c in a[1:]):
                pass                                    # -d, -it, -dit
            else:
                name, val = a[:2], a[2:]
                if not val:
                    val = rest[j + 1] if j + 1 < len(rest) else ""
                    j += 1
                opts[name] = val
            j += 1
        return opts
    return None


@dataclass
class DockerLimits:
    max_memory: str = ""
    cgroup_parent: str = ""

    def violation(self, tool: str, tool_input: dict) -> Optional[str]:
        if tool != "Bash":
            return None
        cmd = str((tool_input or {}).get("command") or "")
        limit = parse_size(self.max_memory) if self.max_memory else None
        for part in re.split(r"&&|\|\||;|\||\n", cmd):
            try:
                toks = shlex.split(part, posix=True)
            except ValueError:
                toks = part.split()
            opts = _run_options(toks)
            if opts is None:
                continue
            mem = opts.get("--memory", opts.get("-m"))
            if limit:
                size = parse_size(mem) if mem else None
                if not size:
                    return f"`docker run` ohne Speicherlimit — setze `--memory {self.max_memory}` (oder weniger)"
                if size > limit:
                    return f"`--memory {mem}` liegt über dem Höchstwert {self.max_memory}"
            if self.cgroup_parent and opts.get("--cgroup-parent") != self.cgroup_parent:
                return f"`docker run` ohne `--cgroup-parent {self.cgroup_parent}` (gemeinsames Speicherbudget aller Agenten-Container)"
        return None


def limits_reason(why: str, lim: DockerLimits) -> str:
    flags = " ".join(f for f in (f"--memory {lim.max_memory}" if lim.max_memory else "",
                                 f"--cgroup-parent {lim.cgroup_parent}" if lim.cgroup_parent else "") if f)
    return (f"Blockiert (Speicherlimit): {why}. Container ohne Limit haben den Host schon in "
            f"den OOM getrieben. Starte ihn mit `docker run {flags} …`; braucht der Lauf mehr, "
            "verkleinere ihn (Zeitraum/Symbole teilen, nacheinander statt parallel).")


def load_limits(raw: Optional[str] = None) -> Optional[DockerLimits]:
    raw = os.environ.get(LIMITS_ENV, "") if raw is None else raw
    if not raw.strip():
        return None
    data = json.loads(raw)
    lim = DockerLimits(max_memory=str(data.get("max_memory") or ""),
                       cgroup_parent=str(data.get("cgroup_parent") or ""))
    if lim.max_memory and not parse_size(lim.max_memory):
        raise ValueError(f"{LIMITS_ENV}: max_memory {lim.max_memory!r} ist keine Größe")
    return lim if (lim.max_memory or lim.cgroup_parent) else None


# Per-project Docker socket: in deployments where agents reach Docker only
# through a restricting proxy with one socket per project, env
# ``AT_DOCKER_SOCK_DIR`` names the directory holding ``<project>/docker.sock``.
# Chat sessions of a project get DOCKER_HOST pointing there (fail-closed: no
# socket for the project = no Docker). Unset = inherit the process env.
SOCK_DIR_ENV = "AT_DOCKER_SOCK_DIR"


def docker_env(project: str) -> dict[str, str]:
    d = os.environ.get(SOCK_DIR_ENV, "").strip()
    if not d:
        return {}
    return {"DOCKER_HOST": f"unix://{d.rstrip('/')}/{project}/docker.sock"}


# Workers: the socket for every run that rolls nothing out (planner, normal
# stages, scouts, lead). Env ``AT_STAGE_DOCKER_HOST`` = a DOCKER_HOST value; the
# proxy behind it lets them read the project's services but change only their
# own throwaway containers. Release stages keep the worker's DOCKER_HOST, which
# the other runs may not name in a command (a slip, not a determined attempt:
# they live in the same container). Unset = one socket for all.
STAGE_HOST_ENV = "AT_STAGE_DOCKER_HOST"


def stage_docker_env() -> dict[str, str]:
    host = os.environ.get(STAGE_HOST_ENV, "").strip()
    return {"DOCKER_HOST": host} if host else {}


def release_socket_violation(tool: str, tool_input: dict) -> Optional[str]:
    """Reason why a command that names another socket next to the stages' one
    (``<dir>/<project>/docker.sock``) is refused, or None."""
    own = re.sub(r"^unix://", "", os.environ.get(STAGE_HOST_ENV, "").strip())
    base = os.path.dirname(os.path.dirname(own))
    if tool != "Bash" or len(base) < 2:
        return None
    cmd = str((tool_input or {}).get("command") or "")
    if any(m != own for m in re.findall(re.escape(base) + r"/[^\s/\"']+/docker\.sock", cmd)):
        return ("der Befehl nennt den Docker-Zugang der Rollout-Stufen. Dienste ändert nur die Rollout-Stufe nach "
                "Freigabe des Users; im Ergebnis nennen, was dort zu tun ist")
    return None


def deny_reason(why: str) -> str:
    return (f"Blockiert (Deploy-Sperre): {why}. Agenten deployen nie — kein Deploy-Profil, "
            "nichts auf das Deploy-Laufwerk. Baue und teste ohne Deploy-Profil "
            "(z. B. `mvn verify`); deployt wird vom Nutzer selbst nach dem Merge.")


def load(raw: Optional[str] = None) -> Optional[Guard]:
    raw = os.environ.get(ENV, "") if raw is None else raw
    if not raw.strip():
        return None
    data = json.loads(raw)
    g = Guard(paths=list(data.get("paths") or []), profiles=list(data.get("profiles") or []),
              patterns=list(data.get("patterns") or []))
    return g or None


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _check(d: dict, g: Optional[Guard], lim: Optional[DockerLimits] = None) -> Optional[str]:
    """Deny reason for one hook input (deploy guard, worktree builds, container limits)."""
    tool, inp = d.get("tool_name") or "", d.get("tool_input") or {}
    why = g.violation(tool, inp) if g else None
    if why:
        return deny_reason(why)
    why = worktree_violation(tool, inp, d.get("cwd")) or nested_claude_violation(tool, inp) \
        or release_socket_violation(tool, inp)
    if why:
        return f"Blockiert: {why}."
    why = lim.violation(tool, inp) if lim else None
    return limits_reason(why, lim) if why else None


def sdk_matchers() -> list:
    """HookMatcher list for ClaudeAgentOptions(hooks={"PreToolUse": ...}): the
    worktree check always, the deploy guard when configured."""
    g, lim = load(), load_limits()
    from claude_agent_sdk import HookMatcher

    async def hook(input_data: dict, tool_use_id, context):
        why = _check(input_data or {}, g, lim)
        return _deny(why) if why else {}

    return [HookMatcher(matcher=MATCHER, hooks=[hook])]


def sdk_hooks() -> Optional[dict]:
    """hooks= value for ClaudeAgentOptions, or None without a guard."""
    m = sdk_matchers()
    return {"PreToolUse": m} if m else None


def cli_settings() -> Optional[str]:
    """--settings JSON for a `claude -p` run (always: the worktree check)."""
    cmd = f"{shlex.quote(sys.executable)} -m agent_team.guard"
    from . import browser_guard  # the logged-in browser: no actions in the user's name unattended
    from . import mcp_guard      # account connectors and plugin servers: never unattended
    return json.dumps({"hooks": {"PreToolUse": [
        {"matcher": MATCHER, "hooks": [{"type": "command", "command": cmd}]},
        browser_guard.cli_settings_hook(), mcp_guard.cli_settings_hook()]}})


def main() -> None:
    try:
        d = json.load(sys.stdin)
    except ValueError:
        return
    why = _check(d, load(), load_limits())
    if why:
        print(json.dumps(_deny(why)))


if __name__ == "__main__":
    main()
