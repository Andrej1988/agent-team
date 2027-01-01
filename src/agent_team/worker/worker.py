"""Tasks agent worker — one container per project (agent-team-worker-<id>).

Polls the project's tasks API
(``TASKS_API_URL=http://agent-team-web:8000/p/<project>``) for refine /
execute / plan / stage work, runs a Claude (SDK) or Codex (CLI) session per
item, streams every event back via POST /event/<kind> and reports the result.

What is project-specific comes from the project's team definition
(``WORKER_TEAM_DIR``, = /teams/<project>): ``team.yaml`` (repos, repo_prefix,
``worker.label`` / ``worker.execute_conventions``) and ``roles/*.md``.

The image is agent-team-chat's (claude_agent_sdk, both agent CLIs,
tasks_api.py and model_catalog.py under /app).
"""

from __future__ import annotations

import asyncio
import fcntl
import http.client
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import tasks_api  # base/tasks_api.py, on PYTHONPATH

import yaml

from .. import log_redaction
from .. import budget, complexity, git_identity, guard, mcp_guard, triggers
from ..agent_notes import QUIET_NOTE
from ..chat import auth as chat_auth
from ..chat import claude_login
from ..tasks import stage_result
from . import affected, docker_gc, evidence, live_run, monitor_control, pipeline, release_watch, scouts, suites, test_gate, workspace
from . import usage as usage_fwd

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

# The worker never calls the chat service: should its token be set here by
# mistake, at least the agents do not inherit it.
os.environ.pop(chat_auth.ENV, None)
# Unattended sessions never use the account's connectors (mcp_guard.py): do
# not even load them. Stage agents and what they start inherit this.
os.environ.setdefault(mcp_guard.CONNECTORS_ENV, "false")

# ---- Logging --------------------------------------------------------------

_TZ = ZoneInfo("Europe/Berlin")


class _BerlinFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):  # noqa: N802
        return datetime.fromtimestamp(record.created, tz=_TZ).strftime(
            datefmt or "%Y-%m-%d %H:%M:%S"
        )


log_redaction.install()  # mask credentials in every log record
_handler = logging.StreamHandler()
_handler.setFormatter(
    _BerlinFormatter("%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
)
logging.basicConfig(level=logging.INFO, handlers=[_handler])
log = logging.getLogger("tasks-worker")

# tasks_api wraps HTTP/URL errors in TasksApiError, but a socket timeout or
# reset *while reading the body* escapes as a bare OSError (TimeoutError,
# ConnectionResetError). The poll loop must survive both: on 10-01 a slow
# monitoring backend killed the worker with an uncaught TimeoutError.
_API_ERRORS = (tasks_api.TasksApiError, OSError)


# ---- Config ---------------------------------------------------------------

CWD = os.environ.get("WORKER_CWD", "/workspace")
TEAM_DIR = Path(os.environ.get("WORKER_TEAM_DIR", "/team"))


def _load_team() -> dict:
    try:
        return yaml.safe_load((TEAM_DIR / "team.yaml").read_text(encoding="utf-8")) or {}
    except OSError:
        return {}


TEAM = _load_team()
_WORKER_CFG = TEAM.get("worker") or {}
# "the shop monorepo", "the docs workspace", …
# Project id from TASKS_API_URL (…/p/<id>): names the agents' git identity.
_api_url = os.environ.get("TASKS_API_URL", "").rstrip("/")
PROJECT_ID = _api_url.rsplit("/p/", 1)[1] if "/p/" in _api_url else "project"
release_watch.OWN = PROJECT_ID
PROJECT_LABEL = str(_WORKER_CFG.get("label") or f"the {TEAM.get('project') or 'project'} repository")
EXECUTE_CONVENTIONS = " ".join(str(_WORKER_CFG.get("execute_conventions") or "").split())
REPO_PREFIX = str(TEAM.get("repo_prefix") or "")
# Default model — used as the fallback when the kind-specific overrides
# aren't set. None => Claude CLI's default (currently Fable 5 — the
# top-tier model; set WORKER_*_MODEL to avoid its high per-token cost).
MODEL = os.environ.get("WORKER_MODEL") or None
# Per-kind overrides. Recommended cost setup: cheap Haiku for refine
# (read-only Read/Grep/Glob exploration), default Sonnet/Opus for
# execute (multi-file edits + tests). Example:
#   WORKER_REFINE_MODEL=claude-haiku-4-5
#   WORKER_EXECUTE_MODEL=claude-sonnet-5
REFINE_MODEL = os.environ.get("WORKER_REFINE_MODEL") or MODEL
EXECUTE_MODEL = os.environ.get("WORKER_EXECUTE_MODEL") or MODEL


def _normalise_backend(raw: str | None) -> str:
    b = (raw or "claude").strip().lower()
    return "codex" if b in {"codex", "gpt", "chatgpt"} else "claude"


# Fallback backend for tasks whose model override is empty (or an ID we
# don't recognise). Per-task overrides now pick the backend themselves —
# see _backend_for() — so this only decides the "Default (env)" case.
TASKS_AGENT_BACKEND = _normalise_backend(os.environ.get("TASKS_AGENT_BACKEND"))

# Model-ID -> backend routing. Bare aliases ("opus", "sonnet") are Claude
# CLI shorthands; everything gpt/o-series/codex goes to the Codex CLI.
# Kept in sync with resolve_backend() in the monitoring backend's
# routers/tasks.py (the two processes share no filesystem).
_CLAUDE_ALIASES = {"haiku", "sonnet", "opus", "fable", "default"}
_CODEX_PREFIXES = ("gpt-", "gpt5", "gpt6", "o1", "o3", "o4", "codex")


def _backend_for(model: str | None) -> str:
    """Which agent backend runs `model`.

    This is what makes the Tasks UI's per-task model picker able to mix
    Claude and Codex: the backend is a property of the chosen model, not a
    process-wide env var. An empty override (or an ID we can't classify,
    e.g. a custom WORKER_MODEL) falls back to TASKS_AGENT_BACKEND rather
    than guessing."""
    m = (model or "").strip().lower()
    if not m:
        return TASKS_AGENT_BACKEND
    if m.startswith("claude-") or m in _CLAUDE_ALIASES:
        return "claude"
    if m.startswith(_CODEX_PREFIXES):
        return "codex"
    log.warning(
        "unrecognised model %r — falling back to backend %r", model, TASKS_AGENT_BACKEND
    )
    return TASKS_AGENT_BACKEND
POLL_INTERVAL_S = float(os.environ.get("WORKER_POLL_INTERVAL", "2.0"))

# Concurrency caps.
#   Refines are read-only, so multiple sessions are safe — limit only to
#   avoid runaway parallel-token costs.
#   Executes write to the repo. We gate them by sub-repo so two tasks that
#   touch disjoint sub-repos can still run together; MAX_PARALLEL_EXECUTES
#   is just a sanity cap.
MAX_PARALLEL_REFINES = int(os.environ.get("WORKER_MAX_REFINES", "2"))
MAX_PARALLEL_EXECUTES = int(os.environ.get("WORKER_MAX_EXECUTES", "4"))

# Substrings that indicate the Claude SDK was rejected because the org hit
# its Anthropic usage limit. We surface this distinctly from generic
# failures so the UI can offer a clean Retry once the monthly cap resets,
# and so we don't trash refined_spec / pending_reply / session_id.
#
# Two tiers, because we match against two very different sources:
#   _LIMIT_PATTERNS_EXC  — a raised exception / SDK error string. The text
#     comes from the SDK, never from the model, so broad matching ("rate
#     limit") is safe.
#   _LIMIT_PATTERNS_TEXT — the agent's own assistant text (some SDK/model
#     paths surface the usage-limit notice as plain text instead of raising).
#     The model legitimately *writes about* rate limits when implementing API
#     clients, so this set must be strict: only unambiguous "you hit the cap"
#     phrasings. Notably it must NOT contain bare "rate limit" — that caused a
#     completed run whose summary mentioned a CoinGecko "rate limit" to be
#     mis-flagged as limit_reached (and its summary dropped).
_LIMIT_PATTERNS_EXC: tuple[str, ...] = (
    "monthly usage limit",
    "monthly spend limit",
    "org's monthly",
    "rate_limit_error",
    "usage_limit_exceeded",
    "rate limit",
)
# Machine-generated markers. These cannot occur in prose the model writes
# about someone else's API, so they're safe to match anywhere in the text.
# `cc_cli_limit_message` is the telemetry tag the Claude CLI appends to the
# billing URL in its own limit notice.
_LIMIT_MARKERS_TEXT: tuple[str, ...] = (
    "cc_cli_limit_message",
    "usage_limit_exceeded",
)
# Prose phrasings. The model legitimately *writes about* limits — this repo
# has tasks about the watchdog's own spend-limit handling — so these are
# matched only inside a short trailing message (see _limit_phrase_in_text).
# This set must NOT contain bare "rate limit" or bare "spend limit": the
# first already mis-flagged a finished run whose summary mentioned a
# CoinGecko rate limit, and the second would fire on any task about
# budget caps.
_LIMIT_PATTERNS_TEXT: tuple[str, ...] = (
    "monthly usage limit",
    "monthly spend limit",
    "org's monthly",
    "usage limit reached",
    "claude usage limit",
    "hit your monthly",
    "manage usage credits",
)
# The CLI's limit notice replaces the response and is ~150 chars. A real
# refined spec / execute summary is far longer, so length separates "the
# run was cut short by a cap" from "the agent wrote about caps".
_LIMIT_NOTICE_MAX_CHARS = 600

# The CLI uses this phrasing when *the chosen model* is the blocker rather
# than the account: the plan covers the cheaper models, but a top-tier one
# draws on extra usage credits and the monthly spend cap refuses it. The
# distinction matters because the two need opposite reactions — an
# account-wide cap resets on its own and a retry later works, whereas this
# one will keep failing instantly (1 turn, $0.00) until the user picks a
# different model or raises the cap. Verified 2026-09-11: haiku/sonnet/opus
# answered normally while claude-fable-5-1 returned this notice.
_MODEL_BLOCKED_MARKERS: tuple[str, ...] = (
    "switch to another model",
    "manage usage credits",
)


def _limit_reason(full: str, model: str | None) -> str:
    """Actionable error text for a usage/spend-limit stop.

    Storing the CLI's raw notice tells the user to wait for a reset, which is
    wrong guidance when only the selected model is blocked."""
    s = (full or "").lower()
    if any(m in s for m in _MODEL_BLOCKED_MARKERS):
        name = (model or "").strip() or "the selected model"
        return (
            f"Model {name} is blocked by this account's monthly spend limit for "
            "extra usage credits — the account itself is not out of quota. "
            "Pick a cheaper Claude model (Haiku/Sonnet/Opus are covered by the "
            "plan) or a Codex model for this task, or raise the cap at "
            "claude.ai/settings/usage. Retrying the same model will fail again "
            "immediately."
        )
    return "Anthropic usage/spend limit reached mid-session — partial work preserved" + _limit_reset_note(full)


# "resets 5pm", "reset at 17:30", "try again at 3:05 PM" in a limit notice.
_RESET_RE = re.compile(
    r"(?:resets?|try again)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?(?![\d:])", re.I)
RESET_NOTE = " — Reset laut Meldung: "


def _limit_reset_note(text: str) -> str:
    """The reset time a limit notice names, as a suffix the auto-retry reads
    back from the stored error (and the user sees)."""
    m = _RESET_RE.search(text or "")
    if not m:
        return ""
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower().replace(".", "")
    if ap == "pm" and h < 12:
        h += 12
    elif ap == "am" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return ""
    return f"{RESET_NOTE}{h:02d}:{mi:02d}"


def _is_limit_error(
    err: BaseException | str,
    patterns: tuple[str, ...] = _LIMIT_PATTERNS_EXC,
) -> bool:
    s = str(err).lower()
    return any(p in s for p in patterns)


def _limit_phrase_in_text(full: str, last_block: str = "") -> bool:
    """True when assistant text looks like the CLI's own usage/spend-limit
    notice rather than the agent writing about limits.

    Some SDK paths surface the notice as plain assistant text instead of
    raising, and `_extract_section` falls back to returning the whole text
    when the expected marker is missing — so without this the notice gets
    stored as the task's summary and the task flips to done. That is
    exactly how task #85 ended up "done" with a spend-limit message as its
    execute summary."""
    s = (full or "").lower()
    if any(m in s for m in _LIMIT_MARKERS_TEXT):
        return True
    # Prose match only in a short final message (or a short run overall).
    tail = (last_block or full or "").strip().lower()
    if len(tail) > _LIMIT_NOTICE_MAX_CHARS:
        return False
    return any(p in tail for p in _LIMIT_PATTERNS_TEXT)


# The project's sub-repos (team.yaml `repos`): validates the agent's declared
# `# Repos:` line so we don't write garbage into the task's repos field.
VALID_REPOS: frozenset[str] = frozenset(TEAM.get("repos") or [])
# team.yaml `isolate_repos: true`: the project root is a shared folder (all of
# the user's repos); task workspaces contain only the project's own repos.
ISOLATE_REPOS: frozenset[str] | None = VALID_REPOS if TEAM.get("isolate_repos") else None
# Roles that only start on the user's click (e.g. release-manager); they
# never run hands-off, even on autopilot full-bots.
# One stream-json line can carry a whole image (an agent reading a
# screenshot); the SDK's 1 MB default breaks the stream on such a line.
SDK_MAX_BUFFER_BYTES = 64 * 1024 * 1024
CONFIRM_ROLES: frozenset[str] = frozenset(str(r) for r in TEAM.get("confirm_roles") or [])
HANDS_OFF_ALLOW: tuple[str, ...] = tuple(str(a) for a in TEAM.get("hands_off_allow") or [])
# Task worktrees (workspace.py): None = off, stages run in the live checkout.
WS = workspace.layout(monitor_control.CONTROL_DIR)
# Test suites the worker runs itself (suites.py): task gates + daily live run.
SUITES = suites.load(TEAM, TEAM_DIR)
if monitor_control.CONTROL_DIR:
    suites.MEMORY_FILE = monitor_control.CONTROL_DIR / "suites" / "memory.json"
    suites.HISTORY_FILE = monitor_control.CONTROL_DIR / "suites" / "history.jsonl"


def _suites() -> dict[str, suites.Suite]:
    """``SUITES`` as team.yaml has them now (a changed limit needs no restart)."""
    global SUITES
    SUITES = suites.reload(SUITES, TEAM_DIR)
    return SUITES


LIVE_SUITES = suites.live_config(TEAM)
# Docker cleanup after finished tasks (docker_gc.py); reports go to this channel.
GC = docker_gc.config(TEAM, LIVE_SUITES["channel"] or next(
    (str(s.get("channel")) for s in TEAM.get("scouts") or [] if isinstance(s, dict) and s.get("lead")
     and s.get("channel")), ""))
COVERAGE_DIFF_MIN = suites.diff_min(TEAM)
# Roles that only run when the task changed code (``code_only_roles: [test-engineer]``):
# otherwise the worker passes the stage itself, no agent (after finished
# implementation work, see _work_before).
CODE_ONLY_ROLES = {str(r) for r in TEAM.get("code_only_roles") or []}
# The plan's closing role (team.yaml final, e.g. reviewer): before it runs the
# task branch is brought up to date with the live branch (_sync_live), so the
# review sees what the release would apply.
FINAL_ROLE: str | None = ((TEAM.get("final") or {}).get("role") or None) if isinstance(TEAM.get("final"), dict) else None
_REPO_LIST = ", ".join(f"`{r}`" for r in sorted(VALID_REPOS)) or "(none configured)"
_REPO_EXAMPLE = ", ".join(sorted(VALID_REPOS)[:2]) or "repo-a, repo-b"

REFINE_SYSTEM = (
    f"You are a refinement agent for {PROJECT_LABEL}. "
    "A user has filed a task with a short title and optional details. "
    "Your job: read enough of the codebase to decide *what to do*, then "
    "write a short conclusion the implementation agent can execute. "
    "Do NOT make code changes. Use Read/Grep/Glob freely; avoid Bash "
    "unless you need to check runtime state.\n\n"
    "Output rules — the spec is the deliverable, keep it tight:\n"
    "- If the Details field below is marked `(empty)`, the user gave "
    "only a title. Before `# Refined spec`, write a `# Details:` "
    "section: 3-5 terse bullets or a short paragraph that captures "
    "what the change should achieve and any constraints you inferred "
    "from the codebase. ≤6 lines. The bridge auto-fills the task's "
    "Details field from this section so the user can review. If "
    "Details is NOT empty, do NOT write a `# Details:` section — "
    "leave the user's wording alone.\n"
    "- Lead the actual spec with `# Refined spec` followed by a "
    "one-sentence summary of the change.\n"
    "- The very next line MUST be:\n"
    f"    `# Repos: {_REPO_EXAMPLE}`\n"
    "  listing every sub-repo your plan will touch, using exact "
    f"directory names from {CWD}/ (one of: {_REPO_LIST}). The user's task may "
    "already have a subset of repos selected — re-list the actual "
    "ones you need; the bridge will reconcile if they differ.\n"
    "  Use `# Repos: -` if no specific sub-repo applies (rare).\n"
    "- Then one line `Komplexität: niedrig|mittel|hoch — <kurzer Grund>`. "
    "It picks the models per role to save usage (niedrig: Sonnet/Haiku, "
    "mittel: Opus only for heavy roles, hoch: Opus almost everywhere). "
    "Small fix / config / clearly scoped = niedrig; new logic across "
    "files = mittel; new models, data correctness risk, architecture, "
    "production or money = hoch. When unsure, the higher one.\n"
    "- Then a short bullet list: files to touch (with paths), the "
    "concrete change in each, and any non-obvious constraint.\n"
    "- No background, no rationale, no walking through the codebase, "
    "no recap of the user's wording. The next agent reads the same "
    "repo and sees the same task title — do not re-explain.\n"
    "- Aim for under ~40 lines in the spec section. Hard cap ~80.\n"
    "- If the task is genuinely ambiguous, write 1-3 specific "
    "clarifying questions under `## Open questions` instead of "
    "guessing — and keep the spec short.\n\n"
    "Everything you write before `# Details:` or `# Refined spec` is "
    "scratch and is discarded; only `# Details:` (if emitted) is "
    "saved to the details field, and only `# Refined spec` to end-of-"
    "message is saved as refined_spec."
)

REPOS_LINE_RE = re.compile(r"^#\s*Repos\s*:\s*(.+?)\s*$", re.MULTILINE)
DETAILS_BLOCK_RE = re.compile(
    r"^#\s*Details\s*:\s*\n?(.*?)(?=^#\s|\Z)",
    re.MULTILINE | re.DOTALL,
)


def _extract_declared_details(full_text: str) -> str | None:
    """Pull the `# Details:` section out of the agent's full assistant
    text (scratch + spec). Returns the trimmed block, or None if missing.
    Called only when the task's details field was empty going in."""
    if not full_text:
        return None
    m = DETAILS_BLOCK_RE.search(full_text)
    if not m:
        return None
    block = m.group(1).strip()
    return block or None


def _extract_declared_repos(spec: str) -> list[str] | None:
    """Pull the `# Repos: ...` line out of a refined spec. Returns:
      * list of repos (possibly empty, if agent wrote `# Repos: -`)
      * None if the line is missing entirely (older spec or agent
        ignored the instruction) — caller should leave repos alone
    """
    if not spec:
        return None
    m = REPOS_LINE_RE.search(spec)
    if not m:
        return None
    raw = m.group(1).strip()
    if raw in ("-", "none", "(none)", ""):
        return []
    parts = [p.strip() for p in raw.split(",")]
    out: list[str] = []
    for p in parts:
        if not p:
            continue
        # Tolerate the short form ("intraday" → "demo-intraday")
        norm = p if p in VALID_REPOS else f"{REPO_PREFIX}{p}"
        if norm in VALID_REPOS and norm not in out:
            out.append(norm)
    return out

REFINE_SPEC_MARKER = "# Refined spec"

# ---- Worker core ----------------------------------------------------------

def _not_user_paused(tasks: list[dict]) -> list[dict]:
    """Drop tasks the user paused (``user_paused_at`` set)."""
    return [t for t in tasks if not t.get("user_paused_at")]


def _format_task_prompt(task: dict) -> str:
    repos = ", ".join(task.get("repos") or []) or "(none specified)"
    details = (task.get("details") or "").strip()
    parts = [
        f"## Task #{task['id']} — {task['title']}",
        f"Priority: {task['prio']}  Sub-repos: {repos}",
        "",
        *pipeline.outside_note(task),
        "### Details",
        details if details
            else "(empty) — user submitted only a title. Emit a `# Details:` "
                 "section per the output rules so the bridge fills the field.",
    ]
    parts += [
        "",
        "Refine this into a spec. Read what you need from the repo, then "
        f"write `{REFINE_SPEC_MARKER}` followed by the plan.",
    ]
    return "\n".join(parts)


def _now_iso() -> str:
    return datetime.now(_TZ).isoformat(timespec="seconds")


def _event(kind: str, **fields) -> dict:
    """Build a JSONL event with ts + event kind + extra fields."""
    out = {"ts": _now_iso(), "event": kind}
    out.update(fields)
    return out


def _serialise_tool_use(blk: ToolUseBlock) -> dict:
    inp = blk.input or {}
    return {"id": blk.id, "name": blk.name, "input": inp}


def _serialise_tool_result(blk: ToolResultBlock) -> dict:
    content = blk.content
    if isinstance(content, list):
        text = "\n".join(
            c.get("text", "") if isinstance(c, dict) else str(c) for c in content
        )
    else:
        text = str(content) if content is not None else ""
    return {
        "tool_use_id": getattr(blk, "tool_use_id", None),
        "is_error": bool(getattr(blk, "is_error", False)),
        "text": text[:8000],
    }


def _extract_section(full_text: str, marker: str) -> str | None:
    """Pull `marker` section (and everything after) out of the agent's
    final assistant text. Falls back to the whole text if marker is
    absent — the user can still review it."""
    if not full_text.strip():
        return None
    idx = full_text.find(marker)
    if idx >= 0:
        section = full_text[idx:].strip()
        return section or None
    return full_text.strip()


def _extract_spec(full_text: str) -> str | None:
    return _extract_section(full_text, REFINE_SPEC_MARKER)


def _system_prompt_from_options(options: ClaudeAgentOptions, kind: str) -> str:
    """The role/system text a run was configured with. The Claude SDK reads
    it from `options.system_prompt`; the Codex runner has to pass it over
    stdin itself, and must not re-derive it from `kind` — pipeline stages
    carry their own role prompt in the same field."""
    sp = getattr(options, "system_prompt", None)
    if isinstance(sp, dict):
        append = sp.get("append")
        if isinstance(append, str) and append.strip():
            return append
    elif isinstance(sp, str) and sp.strip():
        return sp
    return REFINE_SYSTEM


def _is_readonly_run(kind: str, options: ClaudeAgentOptions) -> bool:
    """refine and advise stages disallow the file-mutating tools; that is
    the signal for 'cheap read-only model' fallbacks and for the Codex
    runtime note (Codex cannot enforce the tool list)."""
    # Keyed on the file tools, not on "any deny list": full-bots implement
    # stages carry Bash(...) denies but still write files.
    disallowed = getattr(options, "disallowed_tools", None) or ()
    return kind == "refine" or "Write" in disallowed


async def _safe_append(task_id: int, kind: str, event: dict) -> None:
    try:
        if event.get("event") == "result":      # carries the cost for the budget
            await asyncio.to_thread(tasks_api.when_back, tasks_api.append_event, task_id, kind, event)
        else:
            await asyncio.to_thread(tasks_api.append_event, task_id, kind, event)
    except Exception:
        log.exception(
            "[task %s] failed to append %s event %s", task_id, kind, event.get("event")
        )


def headless_hooks(stage: bool = False) -> dict:
    """PreToolUse hooks for worker runs: the deploy guard (if configured) and
    no background Bash — nobody resumes the agent once its turn is over."""
    from claude_agent_sdk import HookMatcher

    async def no_background(input_data: dict, tool_use_id, context):
        if ((input_data or {}).get("tool_input") or {}).get("run_in_background"):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": pipeline.NO_BACKGROUND_REASON
                                           + (pipeline.PARK_HINT if stage else "")}}
        return {}

    return {"PreToolUse": [*guard.sdk_matchers(), HookMatcher(matcher="Bash", hooks=[no_background]),
                           HookMatcher(matcher=mcp_guard.MATCHER, hooks=[mcp_guard.headless_hook],
                                       timeout=mcp_guard.HOOK_TIMEOUT_S, on_failure="block")]}


def _stays_running(kind: str, e: Exception) -> bool:
    """A stage whose result found no web app is not failed: it stays running
    and the next poll asks its session for the result again. (Not for Codex:
    it would start anew, a release a second time.)"""
    return (kind.startswith("stage_") and getattr(e, "status", None) is None
            and isinstance(e, (tasks_api.TasksApiError, OSError, http.client.HTTPException)))


class DeadResume(Exception):
    """The stored agent session could not be continued; nothing was said yet."""


ASK_AGAIN_MAX = 2


async def _run_agent_session(
    task: dict,
    *,
    kind: str,
    prompt: str,
    options: ClaudeAgentOptions,
    extract: "callable[[str], str | None]",
    complete_fn: "callable[[int, str], object]",
    fail_fn: "callable[[int, str], object]",
    no_output_msg: str,
    complete_label: str,
    complete_field: str,
    backend: str | None = None,
    on_session: "callable[[str, str], object] | None" = None,
    require_marker: str | None = None,
    raise_dead_resume: bool = False,
    ask_again: "callable[[str], str | None] | None" = None,
) -> tuple[str | None, str]:
    """Drive one Claude session for a task, streaming events as <kind>.jsonl
    and posting the extracted final section to the monitoring backend on
    success (or marking failed). Returns (section, full_text); section is
    the post-marker block (or None on failure), full_text is the full
    assistant output including scratch — useful for parsing
    pre-marker directives like `# Details:`. Shared by refine_one,
    plan_one and stage_one.

    `on_session(session_id, backend)` is called once the agent minted its
    session id (pipeline stages persist it per stage so a needs_input
    answer can resume); refine keeps its task-level persistence.

    `raise_dead_resume`: a resumed session that breaks before the agent said
    anything raises DeadResume instead of failing the task.

    `ask_again(section)` may return a message about the finished result; it
    goes into the same session, and the agent answers with a new result, about
    which it is asked once more (ASK_AGAIN_MAX, and never the same twice)."""
    # Backend comes from the caller, which resolved it from the task's own
    # model override (_backend_for). Falls back to the env default only when
    # the caller didn't resolve one.
    if (backend or TASKS_AGENT_BACKEND) == "codex":
        return await _run_codex_agent_session(
            task, kind=kind, prompt=prompt, options=options, extract=extract,
            complete_fn=complete_fn, fail_fn=fail_fn, no_output_msg=no_output_msg,
            complete_label=complete_label, complete_field=complete_field,
            on_session=on_session,
        )
    tid = task["id"]
    log.info("%s task #%s — %r", kind, tid, task["title"])
    await _safe_append(tid, kind, _event("start", task_id=tid, title=task["title"]))

    final_text_parts: list[str] = []
    # Terminal state reported by the SDK's ResultMessage. Far more reliable
    # than sniffing assistant text, which is why it is checked first below.
    result_meta: dict[str, object] = {}
    saved_sid, spoke = None, False
    first: str | None = None        # the result as it was before ``ask_again`` asked about it

    async def hand_in(section: str, full: str) -> tuple[str | None, str]:
        try:
            await asyncio.to_thread(complete_fn, tid, section)
            await _safe_append(tid, kind, _event(complete_label, **{complete_field: len(section)}))
            log.info("%sd task #%s (%d chars)", kind, tid, len(section))
            return section, full
        except Exception as e:
            log.exception("[task %s] %s complete POST failed", tid, kind)
            await _safe_append(tid, kind, _event("error", message=f"complete POST failed: {e}"))
            if _stays_running(kind, e):
                return section, full
            try:
                await asyncio.to_thread(fail_fn, tid, str(e))
            except Exception:
                pass
            return None, full
    client = ClaudeSDKClient(options=options)
    try:
        await client.connect()
        pending: str | None = prompt
        nudged, asked = False, []
        resent = False
        while pending is not None:
            sent = pending
            await client.query(sent)
            pending = None
            parts_before = len(final_text_parts)
            turns = None
            async for msg in client.receive_response():
                if isinstance(msg, RateLimitEvent):
                    raw = getattr(getattr(msg, "rate_limit_info", None), "raw", None)
                    await asyncio.to_thread(usage_fwd.forward, raw, f"task-{tid}")
                    continue
                if isinstance(msg, SystemMessage) and msg.subtype == "init":
                    data = msg.data or {}
                    model = data.get("model")
                    sid = data.get("session_id")
                    # Persist the Claude SDK session_id so the user can reply
                    # to a refined task and we resume the same conversation.
                    # Only meaningful for refine — execute is single-shot.
                    if kind == "refine" and sid and task.get("session_id") != sid:
                        try:
                            await asyncio.to_thread(
                                tasks_api.set_session_id, tid, sid, "claude"
                            )
                            task["session_id"] = sid
                            task["session_backend"] = "claude"
                        except Exception:
                            log.exception("[task %s] failed to persist session_id", tid)
                    elif on_session is not None and sid and sid != saved_sid:   # every query says init again
                        saved_sid = sid
                        try:
                            await asyncio.to_thread(on_session, sid, "claude")
                        except Exception:
                            log.exception("[task %s] %s: failed to persist session_id", tid, kind)
                    await _safe_append(tid, kind, _event("init", model=model, session_id=sid))
                elif isinstance(msg, AssistantMessage):
                    spoke = True
                    for blk in msg.content:
                        if isinstance(blk, TextBlock):
                            text = blk.text.rstrip()
                            if text:
                                final_text_parts.append(text)
                                await _safe_append(tid, kind, _event("text", text=text))
                        elif isinstance(blk, ToolUseBlock):
                            await _safe_append(
                                tid, kind, _event("tool_use", **_serialise_tool_use(blk))
                            )
                        elif isinstance(blk, ThinkingBlock):
                            await _safe_append(tid, kind, _event("thinking"))
                elif isinstance(msg, UserMessage):
                    for blk in getattr(msg, "content", []) or []:
                        if isinstance(blk, ToolResultBlock):
                            await _safe_append(
                                tid, kind, _event("tool_result", **_serialise_tool_result(blk))
                            )
                elif isinstance(msg, ResultMessage):
                    budget.record_cost(getattr(msg, "total_cost_usd", None), f"{PROJECT_ID}:task-{tid}:{kind}")
                    result_meta = {
                        "is_error": bool(getattr(msg, "is_error", False)),
                        "subtype": getattr(msg, "subtype", None),
                        "stop_reason": getattr(msg, "stop_reason", None),
                        "api_error_status": getattr(msg, "api_error_status", None),
                        "terminal_reason": getattr(msg, "terminal_reason", None),
                    }
                    turns = getattr(msg, "num_turns", None)
                    usage = getattr(msg, "usage", None)
                    await _safe_append(
                        tid,
                        kind,
                        _event(
                            "result",
                            duration_ms=getattr(msg, "duration_ms", None),
                            num_turns=getattr(msg, "num_turns", None),
                            cost_usd=getattr(msg, "total_cost_usd", None),
                            usage=dict(usage) if isinstance(usage, dict) else None,
                            backend="claude",
                            **result_meta,
                        ),
                    )
            # A resumed session sometimes answers in a fraction of a second with
            # zero turns and no text: the message was never processed. Send the
            # very same message once more, so the user's answer is not lost.
            if (turns == 0 and not resent and len(final_text_parts) == parts_before
                    and not result_meta.get("is_error")):
                resent = True
                pending = sent
                log.info("[task %s] %s: empty turn (0 turns) — sending the message again", tid, kind)
                await _safe_append(tid, kind, _event("user_reply", text=sent))
                continue
            # A stage that ended its turn without the result block (typically
            # "I'll report back" after starting something in the background)
            # gets one nudge in the same session instead of a question to the user.
            so_far = "\n\n".join(final_text_parts)
            cut_off = result_meta.get("is_error") or _limit_phrase_in_text(so_far, final_text_parts[-1] if final_text_parts else "")
            if ask_again and len(asked) < ASK_AGAIN_MAX and not cut_off and require_marker and require_marker in so_far:
                section = extract(so_far) or ""
                pending = await asyncio.to_thread(ask_again, section)
                if pending in asked:
                    pending = None
                if pending:
                    asked.append(pending)
                    first = section
                    log.info("[task %s] %s: asked about its result once", tid, kind)
                    await _safe_append(tid, kind, _event("user_reply", text=pending))
            elif require_marker and not nudged and not cut_off and require_marker not in so_far:
                nudged = True
                pending = pipeline.WAIT_NUDGE.format(marker=require_marker) + (
                    pipeline.PARK_HINT if on_session is not None else "")    # only stages can wait
                log.info("[task %s] %s ended without %r — nudging once", tid, kind, require_marker)
                await _safe_append(tid, kind, _event("user_reply", text=pending))
    except Exception as e:
        if first:
            log.warning("[task %s] %s: broke off when asked about its result, the first one counts: %s", tid, kind, e)
            return await hand_in(first, "\n\n".join(final_text_parts))
        if raise_dead_resume and not spoke and not _is_limit_error(e) and not claude_login.is_auth_error(str(e)):
            raise DeadResume(str(e)) from e
        if _is_limit_error(e):
            log.warning("[task %s] %s hit Anthropic usage limit: %s", tid, kind, e)
            await _safe_append(
                tid, kind,
                _event("limit_reached", message=str(e)),
            )
            try:
                await asyncio.to_thread(
                    tasks_api.mark_limit_reached,
                    tid,
                    _limit_reason(str(e), getattr(options, "model", None)),
                    kind,
                )
            except Exception:
                log.exception(
                    "[task %s] limit_reached callback failed, falling back to fail",
                    tid,
                )
                try:
                    await asyncio.to_thread(fail_fn, tid, str(e))
                except Exception:
                    log.exception(
                        "[task %s] failed to mark %s failed after limit fallback",
                        tid, kind,
                    )
            return None, ""

        message = claude_login.AUTH_ERROR if claude_login.is_auth_error(str(e)) else str(e)
        log.exception("[task %s] %s failed", tid, kind)
        await _safe_append(tid, kind, _event("error", message=message))
        try:
            await asyncio.to_thread(fail_fn, tid, message)
        except Exception:
            log.exception("[task %s] failed to mark %s failed", tid, kind)
        return None, ""
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    full = "\n\n".join(final_text_parts).strip()
    last_block = final_text_parts[-1] if final_text_parts else ""

    # A session can end badly in three ways, none of which may complete the
    # task. They're checked before extract() because _extract_section falls
    # back to returning the whole assistant text when the expected marker is
    # missing — so anything the run printed instead of a spec/summary would
    # otherwise be stored as if it were the finished artefact.
    #
    #   1. The SDK reported a terminal error on the ResultMessage. This is
    #      authoritative; prefer it over reading the prose.
    #   2. The usage/spend-limit notice arrived as plain assistant text
    #      instead of raising (see _limit_phrase_in_text).
    #   3. HTTP 429 from the API surfaced as api_error_status.
    result_is_error = bool(result_meta.get("is_error"))
    api_status = result_meta.get("api_error_status")
    subtype = str(result_meta.get("subtype") or "")
    limit_from_result = (
        api_status == 429
        or _is_limit_error(subtype)
        or _is_limit_error(str(result_meta.get("terminal_reason") or ""))
    )
    limit_from_text = _limit_phrase_in_text(full, last_block)
    if first and (result_is_error or limit_from_result or limit_from_text):
        log.warning("[task %s] %s: broke off when asked about its result, the first one counts (%s)", tid, kind, result_meta)
        return await hand_in(first, full)

    if limit_from_result or limit_from_text:
        why = "result status" if limit_from_result else "assistant text"
        log.warning(
            "[task %s] %s — usage/spend limit detected via %s "
            "(subtype=%r api_status=%r); routing to limit_reached",
            tid, kind, why, subtype or None, api_status,
        )
        await _safe_append(
            tid, kind,
            _event(
                "limit_reached",
                message=f"usage/spend limit surfaced via {why} (mid-session)",
            ),
        )
        reason = _limit_reason(full, getattr(options, "model", None))
        try:
            await asyncio.to_thread(tasks_api.mark_limit_reached, tid, reason, kind)
        except Exception:
            log.exception("[task %s] limit_reached callback failed", tid)
            try:
                await asyncio.to_thread(fail_fn, tid, reason)
            except Exception:
                pass
        return None, full

    if result_is_error and raise_dead_resume and not spoke and api_status is None:
        raise DeadResume(subtype or "error")

    if result_is_error:
        # Errored run that isn't a usage cap (max turns, execution error).
        # Fail it rather than storing whatever text happened to be emitted.
        msg = (claude_login.AUTH_ERROR if api_status == 401 or claude_login.is_auth_error(full)
               else f"agent run ended in error (subtype={subtype or '?'})")
        log.warning("[task %s] %s — %s", tid, kind, msg)
        await _safe_append(tid, kind, _event("error", message=msg))
        try:
            await asyncio.to_thread(fail_fn, tid, msg)
        except Exception:
            log.exception("[task %s] failed to mark %s failed", tid, kind)
        return None, full


    section = extract(full)
    if not section:
        log.warning("[task %s] %s", tid, no_output_msg)
        await _safe_append(tid, kind, _event("error", message=no_output_msg))
        try:
            await asyncio.to_thread(fail_fn, tid, no_output_msg)
        except Exception:
            log.exception("[task %s] failed to mark %s failed", tid, kind)
        return None, full
    return await hand_in(section, full)


async def _run_codex_agent_session(
    task: dict,
    *,
    kind: str,
    prompt: str,
    options: ClaudeAgentOptions,
    extract: "callable[[str], str | None]",
    complete_fn: "callable[[int, str], object]",
    fail_fn: "callable[[int, str], object]",
    no_output_msg: str,
    complete_label: str,
    complete_field: str,
    on_session: "callable[[str, str], object] | None" = None,
) -> tuple[str | None, str]:
    """Codex CLI equivalent of the legacy Claude-SDK task runner."""
    tid = task["id"]
    model = (getattr(options, "model", None) or "").strip()
    readonly = _is_readonly_run(kind, options)
    # We only land here when _backend_for() routed this model to Codex, so a
    # Claude ID can normally no longer reach us. The guard stays for the one
    # case that still can: TASKS_AGENT_BACKEND=codex with an unclassifiable
    # WORKER_*_MODEL that happens to be a Claude ID. Sending that to Codex
    # would be a hard CLI error, so fall back to the Codex default.
    if _backend_for(model) == "claude":
        fallback = REFINE_MODEL if readonly else EXECUTE_MODEL
        log.warning(
            "[task %s] %s: Claude model %r routed to Codex — using %r instead",
            tid, kind, model, fallback or "<cli default>",
        )
        model = (fallback or "").strip()
        if _backend_for(model) == "claude":
            model = ""  # env default is Claude too — let the Codex CLI decide
    system = _system_prompt_from_options(options, kind)
    if readonly and kind != "refine":
        # Codex has no per-tool allow list, so the advise-stage read-only
        # guarantee is prompt-only here. Say it once more, explicitly.
        system += (
            "\n\n[Runtime note] File-mutating tools are disabled by policy for "
            "this run: do not create, edit or delete project files, do not "
            "commit, and use shell commands only for read-only inspection or "
            "delegated analysis."
        )
    # The bridge itself is an isolated Docker container. This host disallows
    # bwrap user namespaces, so do not nest Codex's sandbox inside it.
    cmd = ["codex", "exec", "-", "--json", "--skip-git-repo-check",
           "--dangerously-bypass-approvals-and-sandbox"]
    if model:
        cmd += ["--model", model]
    log.info("%s task #%s — %r (codex model=%s)", kind, tid, task["title"], model or "default")
    await _safe_append(tid, kind, _event("start", task_id=tid, title=task["title"]))
    t_start = datetime.now(_TZ)
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=getattr(options, "cwd", None) or CWD, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, **(getattr(options, "env", None) or {})},
            start_new_session=True,  # own process group: kill takes its tool shells too
        )
        # No wall-clock cap, same as Claude sessions: a stage may legitimately
        # wait on a long delegated backtest.
        stdout, stderr = await proc.communicate(f"{system}\n\n----\n\n{prompt}".encode())
        if proc.returncode:
            raise RuntimeError((stderr.decode(errors="replace") or stdout.decode(errors="replace"))[-1000:])
    except BaseException as exc:
        # Never leave an orphaned Codex editing files after the stage has
        # been marked failed (or the worker is shutting down).
        if proc is not None and proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
        if not isinstance(exc, Exception):
            raise
        log.exception("[task %s] %s Codex failed", tid, kind)
        await _safe_append(tid, kind, _event("error", message=str(exc)))
        try:
            await asyncio.to_thread(fail_fn, tid, str(exc))
        except Exception:
            log.exception("[task %s] failed to mark %s failed", tid, kind)
        return None, ""

    text_parts: list[str] = []
    thread_id: str | None = None
    usage: dict = {}
    turns = 0
    for raw in stdout.decode(errors="replace").splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if event.get("type") == "thread.started":
            thread_id = event.get("thread_id")
            await _safe_append(tid, kind, _event("init", model=model or None, session_id=thread_id))
        elif event.get("type") == "turn.completed":
            turns += 1
            pipeline.accumulate_usage(usage, event.get("usage"))
        item = event.get("item") or {}
        if event.get("type") == "item.completed" and item.get("type") == "agent_message":
            text = (item.get("text") or "").strip()
            if text:
                text_parts.append(text)
                await _safe_append(tid, kind, _event("text", text=text))
    # Codex is subscription-limited like Claude, so its runs are metered the
    # same way: tokens from the turn usage, $ when WORKER_CODEX_PRICES prices
    # the model (cost_usd stays null otherwise => "unpriced" in the UI).
    await _safe_append(
        tid, kind,
        _event(
            "result",
            duration_ms=int((datetime.now(_TZ) - t_start).total_seconds() * 1000),
            num_turns=turns or None,
            cost_usd=pipeline.codex_cost_usd(model, usage),
            usage=usage or None,
            backend="codex",
            model=model or None,
        ),
    )
    if kind == "refine" and thread_id:
        try:
            await asyncio.to_thread(
                tasks_api.set_session_id, tid, thread_id, "codex"
            )
            task["session_backend"] = "codex"
        except Exception:
            log.exception("[task %s] failed to persist Codex session id", tid)
    elif on_session is not None and thread_id:
        try:
            await asyncio.to_thread(on_session, thread_id, "codex")
        except Exception:
            log.exception("[task %s] %s: failed to persist Codex session id", tid, kind)
    full = "\n\n".join(text_parts).strip()

    # Same trap as the Claude path: extract() falls back to the whole text
    # when the marker is missing, so a plan-limit notice would be stored as
    # the finished spec/summary and flip the task to done.
    if _limit_phrase_in_text(full, text_parts[-1] if text_parts else ""):
        log.warning(
            "[task %s] %s — usage/spend limit detected in Codex output; "
            "routing to limit_reached", tid, kind,
        )
        await _safe_append(
            tid, kind,
            _event("limit_reached", message="usage/spend limit surfaced in Codex output"),
        )
        try:
            await asyncio.to_thread(
                tasks_api.mark_limit_reached, tid, _limit_reason(full, model), kind
            )
        except Exception:
            log.exception("[task %s] limit_reached callback failed", tid)
            try:
                await asyncio.to_thread(fail_fn, tid, "usage limit reached mid-session")
            except Exception:
                pass
        return None, full

    section = extract(full)
    if not section:
        await _safe_append(tid, kind, _event("error", message=no_output_msg))
        await asyncio.to_thread(fail_fn, tid, no_output_msg)
        return None, full
    try:
        await asyncio.to_thread(complete_fn, tid, section)
        await _safe_append(tid, kind, _event(complete_label, **{complete_field: len(section)}))
        log.info("%sd task #%s (%d chars, codex)", kind, tid, len(section))
        return section, full
    except Exception as exc:
        log.exception("[task %s] %s complete POST failed", tid, kind)
        await _safe_append(tid, kind, _event("error", message=f"complete POST failed: {exc}"))
        await asyncio.to_thread(fail_fn, tid, str(exc))
        return None, full

async def refine_one(task: dict) -> None:
    pending = (task.get("pending_reply") or "").strip()
    sid = (task.get("session_id") or "").strip()
    is_reply = bool(pending) and bool(sid)
    # Per-task model override (set from the Tasks UI). Empty string / None
    # means "use the env default". The chosen model also decides which
    # agent backend runs this turn.
    refine_model = (task.get("refine_model") or "").strip() or REFINE_MODEL
    backend = _backend_for(refine_model)

    # A session id belongs to the backend that minted it: a Codex thread
    # cannot be resumed by the Claude SDK and vice versa. If the user
    # switched the model across backends between the refine and the reply,
    # resume is impossible — carry the saved spec into a fresh turn instead.
    session_backend = (task.get("session_backend") or "").strip().lower()
    can_resume = is_reply and backend == "claude" and session_backend != "codex"

    if can_resume:
        # Continuation turn — resume the prior Claude session and just
        # send the user's reply as the next message. We tell the agent to
        # always re-emit the spec so refined_spec stays the canonical
        # snapshot even if the answer doesn't materially change the plan.
        prompt = (
            f"[User reply in this refine chat]\n\n{pending}\n\n"
            "Continue refining. After your reply, re-emit the full "
            f"`{REFINE_SPEC_MARKER}` section (including the `# Repos:` "
            "line) so the saved spec stays current. If your reply "
            "doesn't change the plan, re-emit the same spec unchanged."
        )
        opts = ClaudeAgentOptions(
            permission_mode="bypassPermissions",
            hooks=headless_hooks(),
            max_buffer_size=SDK_MAX_BUFFER_BYTES,
            cwd=CWD,
            model=refine_model,
            resume=sid,
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": REFINE_SYSTEM + QUIET_NOTE,
            },
            disallowed_tools=["Write", "Edit", "NotebookEdit", "Bash", *pipeline.HEADLESS_DISALLOWED_TOOLS],
        )
        # Record the user's input in the JSONL so the SSE viewer can
        # render it inline with the agent's response.
        await _safe_append(
            task["id"], "refine",
            _event("user_reply", text=pending),
        )
    else:
        prompt = _format_task_prompt(task)
        opts = ClaudeAgentOptions(
            permission_mode="bypassPermissions",
            hooks=headless_hooks(),
            max_buffer_size=SDK_MAX_BUFFER_BYTES,
            cwd=CWD,
            model=refine_model,
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": REFINE_SYSTEM + QUIET_NOTE,
            },
            # Refine is read-only by convention — keep the agent from
            # mutating the repo even if its prompt drifts.
            disallowed_tools=["Write", "Edit", "NotebookEdit", "Bash", *pipeline.HEADLESS_DISALLOWED_TOOLS],
        )

    # Reply we can't resume — the Codex runner always starts a fresh task
    # turn, and a backend switch invalidates the stored id either way. Carry
    # the saved spec in the prompt so the conversation isn't lost.
    if is_reply and not can_resume:
        if session_backend and session_backend != backend:
            log.info(
                "[task %s] refine reply: session is %s but model %r runs on %s "
                "— starting a fresh turn",
                task["id"], session_backend, refine_model or "<default>", backend,
            )
        prompt = (
            f"{_format_task_prompt(task)}\n\n### Previously refined spec\n"
            f"{task.get('refined_spec') or '(none saved)'}\n\n"
            f"### User reply\n{pending}\n\nRe-emit the complete {REFINE_SPEC_MARKER} section."
        )
        await _safe_append(task["id"], "refine", _event("user_reply", text=pending))

    spec, full = await _run_agent_session(
        task,
        kind="refine",
        prompt=prompt,
        options=opts,
        extract=_extract_spec,
        complete_fn=tasks_api.refine_complete,
        fail_fn=tasks_api.refine_fail,
        no_output_msg="Agent produced no final text — nothing to save as refined spec.",
        complete_label="complete",
        complete_field="spec_chars",
        backend=backend,
    )
    if not spec:
        return

    tid = task["id"]

    # Auto-fill details ONLY on the first refine turn (not on reply
    # turns) and only if the user submitted with empty details. We use
    # the raw `full` text (pre-marker) so we can read the agent's
    # `# Details:` block; the spec proper is just the `# Refined spec`
    # section onward.
    if not is_reply and not (task.get("details") or "").strip():
        details = _extract_declared_details(full)
        if details:
            try:
                await asyncio.to_thread(tasks_api.update_task, tid, details=details)
                await _safe_append(
                    tid, "refine",
                    _event("details_updated", chars=len(details)),
                )
                log.info("[task %s] auto-filled details (%d chars)", tid, len(details))
            except Exception as e:
                log.exception("[task %s] failed to auto-fill details", tid)
                await _safe_append(
                    tid, "refine",
                    _event("error", message=f"details auto-fill failed: {e}"),
                )

    # Reconcile sub-repo selection with what the agent declared.
    declared = _extract_declared_repos(spec)
    if declared is None:
        # Agent didn't emit a `# Repos:` line — leave the user's
        # selection alone rather than guess.
        return
    current = list(task.get("repos") or [])
    if sorted(declared) == sorted(current):
        return
    try:
        await asyncio.to_thread(tasks_api.update_task, tid, repos=declared)
        await _safe_append(
            tid, "refine",
            _event("repos_updated", before=current, after=declared),
        )
        log.info("[task %s] auto-updated repos: %s -> %s", tid, current, declared)
    except Exception as e:
        log.exception("[task %s] failed to auto-update repos", tid)
        await _safe_append(
            tid, "refine",
            _event("error", message=f"repos auto-update failed: {e}"),
        )



async def plan_one(task: dict) -> None:
    tid = task["id"]
    try:
        role = pipeline.load_role("orchestrator")
        catalog = pipeline.load_catalog()
        stages = await asyncio.to_thread(tasks_api.list_stages, tid)
    except Exception as e:
        msg = f"cannot load orchestrator role/catalog: {e}"
        log.exception("[task %s] plan: %s", tid, msg)
        try:
            await asyncio.to_thread(tasks_api.plan_fail, tid, msg)
        except Exception:
            log.exception("[task %s] failed to mark plan failed", tid)
        return
    model = pipeline.orchestrator_model(role, REFINE_MODEL, task.get("plan_model"))
    backend = _backend_for(model)
    prompt = pipeline.build_plan_prompt(task, stages, catalog, CONFIRM_ROLES)
    if WS and WS.ws(tid).is_dir():
        workspace.share_memory(WS.ws(tid), Path(CWD))
    opts = ClaudeAgentOptions(
        permission_mode="bypassPermissions",
        hooks=headless_hooks(),
        max_buffer_size=SDK_MAX_BUFFER_BYTES,
        cwd=str(WS.ws(tid)) if WS and WS.ws(tid).is_dir() else CWD,
        model=model,
        env=guard.stage_docker_env(),
        system_prompt={
            "type": "preset",
            "preset": "claude_code",
            "append": pipeline.role_system_prompt(role, None) + QUIET_NOTE,
        },
        # Planning is read-only by construction.
        disallowed_tools=[*pipeline.ADVISE_DISALLOWED_TOOLS, *pipeline.HEADLESS_DISALLOWED_TOOLS],
    )
    await _run_agent_session(
        task,
        kind="plan",
        prompt=prompt,
        options=opts,
        extract=lambda full: pipeline.extract_last_section(full, pipeline.PLAN_MARKER),
        require_marker=pipeline.PLAN_MARKER,
        complete_fn=tasks_api.plan_complete,
        fail_fn=tasks_api.plan_fail,
        no_output_msg="Orchestrator produced no final text — nothing to save as plan.",
        complete_label="complete",
        complete_field="plan_chars",
        backend=backend,
    )


# A session that breaks the worker each time must not come back forever.
MAX_CUT_RESUMES = 2


async def stage_one(task: dict, stage: dict) -> None:
    tid = task["id"]
    seq = int(stage["seq"])
    attempt = int(stage.get("attempt") or 1)
    kind = f"stage_{seq}"

    def _complete(t: int, section: str, held: dict | None = None):
        # Gate numbers from the raw backtest files, computed here by code
        # (the backend only uses them for roles with metric_files).
        ev = {**evidence.collect(Path(cwd), tid), **_gate_evidence(task, stage, kind, role, env, isolated, section)}
        if release and (gap := _left_behind(tid, section)):
            ev["services"] = gap
        heads = None
        if release and (names := stage_result.parse_stage_result(section).unlock):
            ev["along"], heads = _coming_along(tid, names)
        if watched:
            res = stage_result.parse_stage_result(section)
            # The backend fails such a pass (db._release_gate): then the old images belong back, too.
            left = stage_result.not_corrected(stage_result.release_owes(stages, seq), res.findings)
            ev["release"] = _look_after("fail" if res.verdict == "pass" and left else res.verdict)
        _save_work(section)
        if role.id == FINAL_ROLE and isolated and not _waits(section):
            _note_reviewed(tid, stage_result.parse_stage_result(section).verdict == "pass")
        done = _post_complete(t, seq, attempt, section, ev)
        if release:     # only now: what an undelivered question had named, the user has not seen
            _note_agreed(tid, seq, heads, bool(stage.get("unlocked")), held)
        return done

    def _save_work(section: str | None) -> list[str]:
        """Commit on the task branch and write down what it contains, before
        the result goes out: the web app looks into the change (click_rules.py)
        when it decides how the task goes on. A stage that only waits may have
        a job still writing in the worktree: committed when it has really ended."""
        if not isolated or role.kind != pipeline.KIND_IMPLEMENT or _waits(section):
            return []
        goal = (stage.get("goal") or "").strip()[:1500]
        try:
            repos = workspace.commit(WS, tid, f"Task #{tid} Stufe {seq} · {role.label}\n\n{goal}".strip(), identity)
            workspace.write_state(WS, tid)
        except Exception:  # noqa: BLE001 — never lose the stage result over this
            log.exception("[task %s] %s: commit on the task branch failed", tid, kind)
            return []
        if repos:
            log.info("[task %s] %s committed on %s: %s", tid, kind, workspace.branch(tid), ", ".join(repos))
        return repos

    def _fail(t: int, err: str):
        if watched:
            err = f"{err}\n\n{_look_after('crashed')['text']}"
        return tasks_api.stage_fail(t, seq, attempt, err)

    # A release the autopilot started: this worker looks after it (release_watch.py).
    watched: Path | None = None
    looked: dict = {}

    def _look_after(outcome: str) -> dict:
        if not looked:      # once per run: a result that cannot be delivered ends in _fail
            try:
                looked.update(release_watch.finish(watched, _service_roots(), outcome, ours=_our_services(task, stage)))
            except Exception as e:  # noqa: BLE001 — never lose the stage result, and never call it good
                log.exception("[task %s] %s: look at the services failed", tid, kind)
                looked.update(ok=False, text=f"Die Nachkontrolle der Dienste ist abgebrochen: {e}", rolled_back=[])
        return looked

    def _on_session(sid: str, backend_name: str):
        return tasks_api.set_stage_session(tid, seq, attempt, sid, backend_name)

    try:
        role = pipeline.load_role(stage["role"])
        release = role.id in CONFIRM_ROLES
        common = pipeline.load_common_prompt()
        stages = await asyncio.to_thread(tasks_api.list_stages, tid)
    except Exception as e:
        msg = f"cannot load role {stage.get('role')!r}: {e}"
        log.exception("[task %s] %s: %s", tid, kind, msg)
        try:
            await asyncio.to_thread(_fail, tid, msg)
        except Exception:
            log.exception("[task %s] failed to mark %s failed", tid, kind)
        return

    plan_model = pipeline.orchestrator_model(
        pipeline.load_role("orchestrator"), REFINE_MODEL, task.get("plan_model"),
    )
    cx_model = complexity.stage_model(task, stage, stages, role.tier, role.default_model)
    model = pipeline.stage_model(
        stage, role, REFINE_MODEL, EXECUTE_MODEL, plan_model=plan_model, backend_of=_backend_for,
        complexity_model=cx_model,
    )
    if cx_model:
        log.info("[task %s] stage %s (%s): complexity %s, tier %s -> %s", tid, seq, role.id,
                 task.get("complexity"), complexity.tier_of(role.tier, role.default_model), model)
    if (stage.get("model") or "").strip() and model != stage["model"].strip():
        log.warning(
            "[task %s] stage %s: model %r is not on the plan's backend (%s) — using %r",
            tid, seq, stage["model"], _backend_for(plan_model), model,
        )
    backend = _backend_for(model)
    answer = (stage.get("pending_answer") or "").strip()
    held = _agreed(tid, seq).get("held") if release else None
    if held:        # the app had asked the user on its own (below); this agent knows only its own question
        stage = {**stage, "questions": held["questions"], "output": held["output"]}
        answer = f"{held['answer']}\n\n{pipeline.ASKED_BETWEEN.format(answer=answer)}" if answer else held["answer"]
    sid = (stage.get("session_id") or "").strip()
    session_backend = (stage.get("session_backend") or "").strip().lower()
    # Resume the same agent session only on Claude with a Claude-minted id;
    # everything else (Codex, cross-backend switch) starts fresh with the
    # previous output + questions + answer in the prompt.
    can_resume = bool(answer) and bool(sid) and backend == "claude" and session_backend != "codex"
    # A session of this very attempt: its run was cut off (worker restart, or
    # its end never reached the web app). Go on in it, without a new answer.
    cut = bool(sid) and stage.get("session_attempt") == attempt
    if cut:
        can_resume = (backend == "claude" and session_backend != "codex"
                      and int(stage.get("session_cuts") or 0) < MAX_CUT_RESUMES
                      # The final review first takes in the live branch again: what it read before is no longer it.
                      and (role.id != FINAL_ROLE or bool(answer)))

    def _fresh_prompt() -> str:
        p = pipeline.build_stage_prompt(task, stage, stages, role, CONFIRM_ROLES, HANDS_OFF_ALLOW)
        if answer:
            p += pipeline.build_resume_prompt(stage, answer, fresh=True)
        if cut:
            p += "\n\n" + pipeline.build_cut_prompt(tid, stage, "", release=release, fresh=True)
        return p

    if can_resume and cut:
        prompt = pipeline.build_cut_prompt(tid, stage, answer, release=release, fresh=False)
    elif can_resume:
        prompt = pipeline.build_resume_prompt(stage, answer, fresh=False)
    else:
        prompt = _fresh_prompt()
    own_len = len(prompt)     # what is added below goes with a fresh start, too

    # Task worktree: implement/advise stages work in it; a confirm stage
    # (release) first brings the branch into the live checkout and deploys
    # from there.
    identity = git_identity.stage(PROJECT_ID, role.id)
    cwd, env, isolated, applied = CWD, identity, False, None
    if _uses_workspace(task, stages):
        try:
            if role.id in CONFIRM_ROLES and workspace.APPLY_MODE != "pr":
                if WS.ws(tid).exists():
                    await asyncio.to_thread(_refuse_unreviewed, tid, stages, seq)
                    err = await _sync_live(task, stages, kind, identity,
                                           "Vor dem Übernehmen: der Live-Branch hat sich seit dem Task-Start geändert.", reviewed=False)
                    if err:
                        raise workspace.GitError(err)
                    merged = workspace.read_state(WS, tid).get("merge_unseen")
                    if merged and stage.get("released_by") == stage_result.BY_AUTOPILOT:
                        # The web app let another change go live: it looks at this one anew.
                        await asyncio.to_thread(workspace.write_state, WS, tid)
                        await asyncio.to_thread(_fail, tid, f"{stage_result.MERGED_ANEW} " + "; ".join(
                            f"{c['repo']}: {', '.join(c['files'][:12]) or '?'}" for c in merged)[:1500])
                        return
                applied = await asyncio.to_thread(_apply_branch, tid, identity)
            else:
                await asyncio.to_thread(workspace.ensure, WS, tid, task.get("repos") or [], ISOLATE_REPOS)
                cwd, env, isolated = str(WS.ws(tid)), workspace.stage_env(WS, tid, identity), True
                workspace.share_memory(WS.ws(tid), Path(CWD))
                if role.id == FINAL_ROLE and not answer:
                    err = await _sync_live(task, stages, kind, identity,
                                           "Vor der Endprüfung: der Live-Branch hat sich seit dem Task-Start geändert.")
                    if err:  # the review still runs; the release tries again
                        log.warning("[task %s] %s: %s", tid, kind, err)
        except Exception as e:  # noqa: BLE001 — nothing may start on a state nobody knows
            msg = (f"Arbeitsordner für den Task nicht angelegt: {e}" if role.id not in CONFIRM_ROLES
                   else (f"{stage_result.NOTHING_YET} " if stage.get("released_by") == stage_result.BY_AUTOPILOT else "")
                   + f"Branch {workspace.branch(tid)} nicht übernommen: {e}" if _live_untouched(e)
                   else f"Übernehmen von {workspace.branch(tid)} abgebrochen ({type(e).__name__}: {e}). Ob der "
                        "Live-Ordner sich schon geändert hat, ist unklar — vor dem nächsten Versuch nachsehen.")
            log.warning("[task %s] %s: %s", tid, kind, msg, exc_info=not isinstance(e, workspace.GitError))
            await asyncio.to_thread(_fail, tid, msg[:4000])
            return
        if applied:
            await asyncio.to_thread(_notify_task, tid, "⇢ In den Live-Ordner übernommen",
                                    "\n".join(applied) + "\n\nDeployt wird jetzt aus diesem Stand.")
    # Whatever the stage creates in Docker carries the task's labels (docker_gc).
    env = {**env, **docker_gc.label_env(PROJECT_ID, tid, role.id)}
    if role.id not in CONFIRM_ROLES:   # reads the running services, changes only its own containers
        env.update(guard.stage_docker_env())
    if role.id in CONFIRM_ROLES:   # before the deploy: today's images are the rollback states
        await asyncio.to_thread(_gc_snapshot, tid, role.id)
    if role.id in CONFIRM_ROLES and stage.get("released_by") == stage_result.BY_AUTOPILOT:
        path = Path(_control_dir()) / "releases" / f"{tid}-{seq}.json"
        try:
            await asyncio.to_thread(release_watch.begin, path, _service_roots())
        except Exception as e:  # noqa: BLE001 — without a way back nothing is rolled out
            log.exception("[task %s] %s: state before the release not saved", tid, kind)
            await asyncio.to_thread(_fail, tid, f"{stage_result.NOTHING_YET} Der Stand der Dienste ließ sich nicht "
                                                f"festhalten: {e}")
            return
        watched = path
    if isolated and role.kind == pipeline.KIND_IMPLEMENT and stage.get("output") \
            and stage_result.RETEST_OPTION in answer:
        # The work is done, only its test run had no verdict: measure again.
        await _safe_append(tid, kind, _event("user_reply", text=answer))
        try:
            await asyncio.to_thread(_complete, tid, str(stage["output"]))
            await asyncio.to_thread(workspace.write_state, WS, tid)
        except Exception as e:  # noqa: BLE001
            log.exception("[task %s] %s: repeated test gate failed", tid, kind)
            if _stays_running(kind, e):
                return
            try:
                await asyncio.to_thread(_fail, tid, f"Tests noch einmal messen ist gescheitert: {e}")
            except Exception:  # noqa: BLE001 — already completed, or the web app is down
                log.exception("[task %s] failed to mark %s failed", tid, kind)
        return
    if isolated and role.id in CODE_ONLY_ROLES and not answer and _work_before(stages, seq):
        try:
            changed = await asyncio.to_thread(test_gate.code_changed, WS, tid)
        except Exception:  # noqa: BLE001 — cannot tell: let the stage run
            log.exception("[task %s] %s: code-change check failed", tid, kind)
            changed = True
        if not changed:
            log.info("[task %s] %s: %s skipped — no code changed", tid, kind, role.id)
            text = test_gate.stage_output(
                "pass", f"Übersprungen: der Task hat bisher keinen Code und keine Tests geändert "
                        f"(nur Doku/Konfiguration) — für {role.label} gibt es nichts zu prüfen.")
            await _safe_append(tid, kind, _event("text", text="⏭️ Keine Codeänderung — Stufe ohne Agent bestanden."))
            # still the end gate: config changes can turn a suite red (doc-only repos are skipped there)
            ev = await asyncio.to_thread(_gate_evidence, task, stage, kind, role, env, isolated, text)
            try:
                await asyncio.to_thread(_post_complete, tid, seq, attempt, text, ev)
            except Exception:  # noqa: BLE001
                log.exception("[task %s] %s: skip result not saved", tid, kind)
            return
    if isolated:
        prompt += "\n\n" + workspace.prompt_section(WS, tid)
        if SUITES and role.id not in CONFIRM_ROLES:
            prompt += "\n\n" + pipeline.test_rules(role.kind, sorted(SUITES))
        if SUITES and role.kind == pipeline.KIND_ADVISE:
            try:
                note = await asyncio.to_thread(test_gate.review_note, WS, tid, role.id == FINAL_ROLE)
            except Exception:  # noqa: BLE001 — the review runs without it, but knows
                log.exception("[task %s] %s: test evidence not readable", tid, kind)
                note = "The worker's test evidence is not readable: do not take the test suites as green."
            if note:
                prompt += "\n\n" + note
        if role.id == FINAL_ROLE:
            for look in (test_gate.changed_tests_note, test_gate.new_places_note):
                if text := await asyncio.to_thread(look, WS, tid):
                    prompt += "\n\n" + text
        if role.kind == pipeline.KIND_IMPLEMENT and SUITES:
            await _safe_append(tid, kind, _event("text", text=f"{suites.RUN_TASK} vor der Arbeit: prüfe den Ausgangsstand …"))
            live = suites.load_live_state(monitor_control.CONTROL_DIR)
            action, text = await asyncio.to_thread(_baseline, tid, kind, task, answer, env, live)
            if action != "go":
                await _safe_append(tid, kind, _event("text", text="🧪 Ausgangsstand rot — Rückfrage an dich."
                                                     if action == "ask" else "🧪 Angehalten (Ausgangsstand rot)."))
                try:
                    await asyncio.to_thread(_post_complete, tid, seq, attempt, text, {})
                except Exception:  # noqa: BLE001
                    log.exception("[task %s] %s: baseline result not saved", tid, kind)
                return
            notice = await asyncio.to_thread(test_gate.baseline_notice, WS, tid)
            if notice:
                await _safe_append(tid, kind, _event("text", text=notice[:3000]))
            if text:
                prompt += "\n\n" + text
    # The user opened real money for what the card named, nothing more.
    if release and stage.get("unlocked") and (ask := await asyncio.to_thread(_more_than_agreed, tid, seq, stage["unlocked"])):
        await _safe_append(tid, kind, _event("text", text="🔒 Vor dem Weitermachen gibt es eine neue Rückfrage an dich."))
        try:
            await asyncio.to_thread(_complete, tid, ask, held or {
                "answer": answer, "questions": stage.get("questions") or [], "output": stage.get("output") or ""})
        except Exception as e:  # noqa: BLE001 — not asked, so nothing starts either
            log.exception("[task %s] %s: question about what came in since the go-ahead not delivered", tid, kind)
            if not _stays_running(kind, e):
                try:
                    await asyncio.to_thread(_fail, tid, f"Die Rückfrage zur Freigabe ließ sich nicht stellen: {e}")
                except Exception:  # noqa: BLE001
                    log.exception("[task %s] failed to mark %s failed", tid, kind)
        return
    if applied is not None:
        prompt += "\n\n" + pipeline.RELEASE_APPLIED_NOTE.format(branch=workspace.branch(tid))
        if waiting := {n: s for n, s in (await asyncio.to_thread(_containing, tid)).items() if s["old"]}:
            prompt += "\n\n" + pipeline.SERVICES_NOTE.format(rows=affected.rows(waiting))

    disallowed = pipeline.stage_disallowed_tools(role.kind, task, role.id, CONFIRM_ROLES)
    opt_kwargs: dict = dict(
        permission_mode="bypassPermissions",
        hooks=headless_hooks(stage=True),
        max_buffer_size=SDK_MAX_BUFFER_BYTES,
        cwd=cwd,
        model=model,
        env=env,
        system_prompt={
            "type": "preset",
            "preset": "claude_code",
            "append": pipeline.role_system_prompt(role, common) + QUIET_NOTE,
        },
    )
    opt_kwargs["disallowed_tools"] = [*disallowed, *pipeline.HEADLESS_DISALLOWED_TOOLS]
    if can_resume:
        opt_kwargs["resume"] = sid
    opts = ClaudeAgentOptions(**opt_kwargs)

    log.info(
        "[task %s] %s %s %s model=%s backend=%s resume=%s",
        tid, kind, role.id, role.kind, model or "<cli default>", backend, can_resume,
    )
    if cut:
        await _safe_append(tid, kind, _event("text", text=(
            "↻ Der letzte Lauf wurde unterbrochen (Neustart) — es geht in derselben Sitzung weiter." if can_resume
            else "↻ Der letzte Lauf wurde unterbrochen (Neustart) — die Stufe beginnt mit einem neuen Agenten.")))
    elif answer:
        await _safe_append(tid, kind, _event("user_reply", text=answer))
    run = dict(
        kind=kind,
        extract=lambda full: pipeline.extract_last_section(full, pipeline.STAGE_RESULT_MARKER),
        require_marker=pipeline.STAGE_RESULT_MARKER,
        complete_fn=_complete,
        fail_fn=_fail,
        no_output_msg="Agent produced no final text — nothing to save as stage result.",
        complete_label="complete",
        complete_field="result_chars",
        backend=backend,
        on_session=_on_session,
        ask_again=_questions_back(tid, release=release),
    )
    try:
        section, _ = await _run_agent_session(task, prompt=prompt, options=opts, raise_dead_resume=can_resume, **run)
    except DeadResume as e:
        log.warning("[task %s] %s: session %s cannot be continued (%s) — starting a new one", tid, kind, sid, e)
        await _safe_append(tid, kind, _event("text", text="↻ Die alte Sitzung ließ sich nicht fortsetzen — die "
                                                          "Stufe beginnt mit einem neuen Agenten."))
        opt_kwargs.pop("resume")
        section, _ = await _run_agent_session(task, prompt=_fresh_prompt() + prompt[own_len:],
                                              options=ClaudeAgentOptions(**opt_kwargs), **run)
    if watched and not looked:     # the usage limit ends a run without _complete and _fail
        seen = await asyncio.to_thread(_look_after, "crashed")
        await asyncio.to_thread(_notify_task, tid, "⚠️ Rollout abgebrochen", seen["text"])
    # Once more for a run without a result (crash, limit): its work is kept, too.
    if isolated and role.kind == pipeline.KIND_IMPLEMENT and not _waits(section):
        await asyncio.to_thread(_save_work, section)
        try:
            left = await asyncio.to_thread(workspace.left_out, WS, tid)
            if left:
                await _safe_append(tid, kind, _event("text", text=(
                    "⚠️ Nicht committet (Name sieht nach Geheimnis aus): " + ", ".join(left[:20])
                    + ". Keine Stufe kann das committen — bitte von Hand prüfen und committen.")))
        except Exception:  # noqa: BLE001 — never lose the stage result over this
            log.exception("[task %s] %s: commit on the task branch failed", tid, kind)


def _waits(section: str | None) -> bool:
    return bool(section) and stage_result.parse_stage_result(section).verdict == "wait"


CONFLICT_PROMPT = """Task #{tid}: merge conflict with the live branch — not a new stage, a repair step.

While this task ran, the live branch moved on. In these repos the task branch no
longer combines with it automatically:

{listing}

For each repo: change into its directory, run `git merge <its live branch>`
(named above, e.g. `git merge main`), resolve every conflict so that BOTH sides survive — the
live branch's changes are already live and must not be lost, the task's changes
are reviewed and approved. Where both sides added something at the same place,
keep both (e.g. both settings, both scheduler jobs, both doc paragraphs). Change
nothing beyond what the conflicts require. Then `git add` the files and
`git commit --no-edit`. Check syntax of what you touched (e.g. python -m
py_compile, bash -n, YAML parse); the worker runs the full test suites
afterwards.

End with the line `{marker}` followed by one short line per file: how you
combined the two sides."""


def _resolver_role(stages: list[dict]):
    """The task's last implementing role (e.g. implementation-engineer): it
    knows the code and may write in the worktree."""
    for st in reversed(stages):
        try:
            r = pipeline.load_role(st["role"])
        except Exception:  # noqa: BLE001
            continue
        if r.kind == pipeline.KIND_IMPLEMENT and r.id not in CONFIRM_ROLES:
            return r
    return None


async def _sync_live(task: dict, stages: list[dict], kind: str, identity: dict, why: str, reviewed: bool = True) -> str | None:
    """Bring the task branch up to date with the live branch (workspace.sync_live).
    Conflicts are resolved by one agent session of the task's implementing role
    in the worktree — no extra stage, so a reviewed task does not run into the
    stage limit over a merge (#89). Returns an error text, or None when the
    branch now contains the live branch everywhere. ``reviewed`` False = no
    review comes after this: the task's state then remembers the conflicts as
    ``merge_unseen`` until one has passed (``_note_reviewed``), whatever becomes
    of this run."""
    tid = task["id"]
    env = {**workspace.stage_env(WS, tid, identity), **docker_gc.label_env(PROJECT_ID, tid, "merge"),
           **guard.stage_docker_env()}
    try:
        conflicts = await asyncio.to_thread(workspace.sync_live, WS, tid, env)
    except (workspace.GitError, OSError) as e:
        return f"Abgleich mit dem Live-Branch fehlgeschlagen: {e}"
    if not conflicts:
        return None
    listing = "\n".join(f"- {c['repo']} ({c['path']}), live branch `{c['base']}`: "
                        f"{', '.join(c['files']) or 'files unknown'}" for c in conflicts)
    short = "\n".join(f"· {c['repo']}: {', '.join(c['files'][:6]) or '?'}" for c in conflicts)
    role = _resolver_role(stages)
    if role is None:
        return f"Konflikt mit dem Live-Branch, keine Umsetzungs-Rolle zum Auflösen:\n{short}"
    if not reviewed:
        def note(st: dict) -> None:
            files = {c["repo"]: {*c["files"]} for c in st.get("merge_unseen") or []}
            for c in conflicts:
                files.setdefault(c["repo"], set()).update(c["files"])
            st["merge_unseen"] = [{"repo": r, "files": sorted(f)} for r, f in files.items()]
        await asyncio.to_thread(workspace.update_state, WS, tid, note)
    await asyncio.to_thread(_notify_task, tid, "⚠️ Konflikt mit dem Live-Branch",
                            f"{why}\n{short}\n\n{role.label} führt die Stände zusammen (beide Seiten bleiben "
                            f"erhalten); danach laufen die Test-Suiten auf dem zusammengeführten Stand.")
    result: dict = {}
    disallowed = pipeline.stage_disallowed_tools(pipeline.KIND_IMPLEMENT, task, role.id, CONFIRM_ROLES)
    opts = ClaudeAgentOptions(
        permission_mode="bypassPermissions", hooks=headless_hooks(), max_buffer_size=SDK_MAX_BUFFER_BYTES,
        cwd=str(WS.ws(tid)), model=EXECUTE_MODEL, env=env,
        system_prompt={"type": "preset", "preset": "claude_code",
                       "append": pipeline.role_system_prompt(role, pipeline.load_common_prompt()) + QUIET_NOTE},
        disallowed_tools=[*disallowed, *pipeline.HEADLESS_DISALLOWED_TOOLS],
    )
    log.info("[task %s] %s: resolving merge conflicts with the live branch (%s)", tid, kind,
             ", ".join(c["repo"] for c in conflicts))
    await _run_agent_session(
        task, kind=kind,
        prompt=CONFLICT_PROMPT.format(tid=tid, listing=listing, marker=pipeline.STAGE_RESULT_MARKER),
        options=opts,
        extract=lambda full: pipeline.extract_last_section(full, pipeline.STAGE_RESULT_MARKER),
        require_marker=pipeline.STAGE_RESULT_MARKER,
        complete_fn=lambda _t, section: result.update(ok=section),
        fail_fn=lambda _t, err: result.update(err=err),
        no_output_msg="Konflikt-Agent ohne Ergebnis.",
        complete_label="conflict", complete_field="result_chars",
        backend=_backend_for(EXECUTE_MODEL),
    )
    try:
        # Committed with the markers still in: take the merge back, or the live
        # branch counts as merged in and nobody looks again.
        for c in conflicts:
            p = Path(c["path"])
            if any(workspace.has_markers(p / f) for f in c["files"]):
                await asyncio.to_thread(workspace.reset_to, p, c["head"])
        left = await asyncio.to_thread(workspace.sync_live, WS, tid, env)
    except (workspace.GitError, OSError) as e:
        return f"Abgleich mit dem Live-Branch fehlgeschlagen: {e}"
    if left:
        why_not = f" ({str(result['err'])[:300]})" if result.get("err") else ""
        return ("Konflikt mit dem Live-Branch nicht aufgelöst" + why_not + ":\n"
                + "\n".join(f"· {c['repo']}: {', '.join(c['files'][:6]) or '?'}" for c in left))
    await asyncio.to_thread(_notify_task, tid, "✓ Konflikt mit dem Live-Branch aufgelöst",
                            (str(result.get("ok") or "").strip() or short)[:2500])
    return None


def _uses_workspace(task: dict, stages: list[dict]) -> bool:
    """Tasks whose stages already ran in the live checkout before worktrees
    existed finish there; everything else gets its own worktree."""
    if WS is None:
        return False
    tid = task["id"]
    sp = WS.state_path(tid)
    if WS.ws(tid).exists() or (sp is not None and sp.exists()):
        return True
    return not any(s.get("status") in ("done", "failed", "skipped", "awaiting_input") for s in stages)


def _last_implement(tid: int, seq: int) -> bool:
    """Suites only after the last implement stage (fresh stage list: a
    re-plan may have added stages while this one ran). A release stage still
    to come is no such work: it deploys what was tested, or (pull requests)
    checks its own changes at its end."""
    def is_impl(role_id: str) -> bool:
        if (role_id or "").strip().lower() in CONFIRM_ROLES:
            return False
        try:
            return pipeline.load_role(role_id).kind == pipeline.KIND_IMPLEMENT
        except Exception:  # noqa: BLE001 — unknown role: assume it changes code
            return True
    try:
        return test_gate.last_implement(tasks_api.list_stages(tid), seq, is_impl)
    except Exception:  # noqa: BLE001 — cannot tell: run them (never skip by mistake)
        return True


def _just_reviewed(before: list[dict]) -> bool:
    """The last stage that ran, deploys aside, is a passed final review. One
    that failed or was skipped after its start may have left files too."""
    ran = [s for s in before if s.get("role") not in CONFIRM_ROLES
           and (s.get("status") != "skipped" or s.get("started_at"))]
    last = max(ran, key=lambda s: int(s["seq"]), default={})
    return (last.get("role"), last.get("status"), last.get("verdict")) == (FINAL_ROLE, "done", "pass")


def _refuse_unreviewed(tid: int, stages: list[dict], seq: int) -> None:
    """Operations work may deploy before its review (tasks/db._only_operations),
    because no implementation stage ran. Any other stage can still leave files
    in the worktree, and the release would commit and apply them unseen: look
    at the worktree itself. Raises GitError; nothing has moved then."""
    before = [s for s in stages if int(s["seq"]) < seq]
    if (FINAL_ROLE is None
            or any(s.get("kind") == pipeline.KIND_IMPLEMENT and s.get("role") not in CONFIRM_ROLES for s in before)
            or _just_reviewed(before)):
        return
    repos = workspace.state(WS, tid)["repos"]
    found = [f"{name} ({r['error']})" if r.get("error") else name for name, r in repos.items()
             if r.get("error") or r.get("ahead") or r.get("unsaved")]
    if found:
        raise workspace.GitError(
            f"Im Arbeitsordner liegen Änderungen, die niemand geprüft hat: {', '.join(found)}. "
            f"Bitte neu planen, mit {FINAL_ROLE} vor dieser Stufe.")


def _work_before(stages: list[dict], seq: int) -> bool:
    """Did an implementation stage finish before this one? Only then does "no
    code changed" mean there is nothing to test. A task that starts with its
    test stage asks for the tests themselves."""
    return any(s.get("kind") == pipeline.KIND_IMPLEMENT and s.get("status") == "done" and int(s["seq"]) < seq
               and s.get("role") not in CONFIRM_ROLES and s.get("role") not in CODE_ONLY_ROLES for s in stages)


def _queue_note(tid: int, kind: str):
    """Tells the stage's chat what its test run waits for."""
    return lambda ahead: tasks_api.append_event(
        tid, kind, _event("text", text=f"{suites.RUN_TASK} wartet auf den Lauf von {ahead} …"))


def _baseline(tid: int, kind: str, task: dict, answer: str, env: dict, live: dict) -> tuple[str, str]:
    with suites.caller("baseline", tid, on_wait=_queue_note(tid, kind)):
        return test_gate.baseline(WS, tid, task, _suites(), answer, env, live)


def _about(task: dict | None) -> str:
    """The task's own words: a red test they name is the task's business."""
    return "\n".join(str((task or {}).get(k) or "") for k in ("title", "details", "refined_spec"))


def _gate_evidence(task: dict, stage: dict, kind: str, role, env: dict, isolated: bool, section: str) -> dict:
    """``{"suites": …}`` for the last implement stage: what ran, or why nothing
    did — never silence, so the backend can tell the two apart. {} for every
    other stage."""
    tid, seq = task["id"], int(stage["seq"])
    release = role.id in CONFIRM_ROLES
    if role.kind != pipeline.KIND_IMPLEMENT or (release and not isolated) or not _last_implement(tid, seq):
        return {}
    verdict = stage_result.parse_stage_result(section).verdict
    if verdict not in ("pass", "fail"):
        return {"suites": test_gate.skipped_evidence({"*": f"die Stufe ist noch nicht fertig ({verdict})"})}
    if not isolated:
        return {"suites": test_gate.skipped_evidence({"*": "der Task hat keinen eigenen Arbeitsordner"})}
    if not _suites():
        return {"suites": test_gate.skipped_evidence({"*": "keine Test-Suiten eingerichtet"})}
    return _stage_suites(task, stage, kind, role, env, reuse=release)


def _stage_suites(task: dict, stage: dict, kind: str, role, env: dict, reuse: bool = False) -> dict:
    """End of the last implement stage: commit, run the suites of the changed repos
    (evidence for the backend's gate, ``tasks/db.complete_stage``)."""
    tid, seq = task["id"], int(stage["seq"])
    goal = (stage.get("goal") or "").strip()[:1500]

    def say(text: str) -> None:
        tasks_api.append_event(tid, kind, _event("text", text=text[:3000]))
    try:
        workspace.commit(WS, tid, f"Task #{tid} Stufe {seq} · {role.label}\n\n{goal}".strip(), env)
        try:
            say(f"{suites.RUN_TASK} am Ende der Stufe: Test-Suiten der geänderten Repos laufen …")
        except Exception as e:  # noqa: BLE001 — a note, never a reason not to test
            log.warning("[task %s] %s: note failed: %s", tid, kind, e)
        with suites.caller("end", tid, on_wait=_queue_note(tid, kind)):
            ev = test_gate.end_gate(WS, tid, _suites(), env, diff_min=COVERAGE_DIFF_MIN, about=_about(task),
                                    say=say, reuse=reuse)
    except Exception as e:  # noqa: BLE001 — a gate that cannot run must not pass
        log.exception("[task %s] %s: test suites failed to run", tid, kind)
        why = f"Suiten nicht ausführbar: {e}"
        ev = {"ok": False, "ran": [], "skipped": {}, "report": why,
              "repos": {"(worker)": {"ok": False, "kind": "infra", "summary": why[:1500]}}}
    try:
        say((f"{suites.RUN_TASK} am Ende der Stufe: " if ev["repos"] else "🧪 ") + ev["report"])
    except Exception:  # noqa: BLE001
        pass
    known = {k: v["known"] for k, v in ev["repos"].items() if v.get("ok") and v.get("known")}
    if known:
        _notify_task(tid, "⚠️ Tests rot, aber nicht durch diesen Task",
                     "Normaler Testlauf am Ende der Stufe, nicht der Nachtlauf. Diese Tests schlagen mit demselben Fehler auch auf dem Live-Stand fehl und halten den Task "
                     "nicht auf:\n" + "\n".join(f"- {k}: {t}" for k, ids in known.items() for t in ids[:15])
                     + "\n\nSie gehören repariert, am besten als eigener Task.")
    return {"suites": ev}


# Waits between the tries to deliver a stage's result: a gate can take an hour,
# a restart of the web app must not throw that away.
COMPLETE_RETRY_S = (5, 15, 40, 90, 150)


def _post_complete(tid: int, seq: int, attempt: int, section: str, ev: dict) -> dict | None:
    """``stage_complete``, repeated while the web app is away. When an earlier
    try got no answer, "that stage no longer runs" (409) means it arrived."""
    unclear = False
    for wait in (*COMPLETE_RETRY_S, None):
        try:
            return tasks_api.stage_complete(tid, seq, attempt, section, ev)
        except (tasks_api.TasksApiError, OSError, http.client.HTTPException, ValueError) as e:
            status = getattr(e, "status", None)
            if status == 409 and unclear:
                log.info("[task %s] stage %s: result had arrived already", tid, seq)
                return None
            if wait is None or (status is not None and status < 500):
                raise
            unclear = True
            log.warning("[task %s] stage %s: result not delivered (%s) — again in %s s", tid, seq, e, wait)
            time.sleep(wait)
    return None


def _apply_branch(tid: int, identity: dict) -> list[str]:
    if not WS.ws(tid).exists():
        return []
    try:
        task = tasks_api.get_task(tid) or {}
    except Exception:  # noqa: BLE001 — only its words are missing then
        log.exception("[task %s] task not readable", tid)
        task = {}
    check = None

    def on_run(repos: str) -> None:
        _apply_step(tid, "tests")
        _notify_task(tid, f"{suites.RUN_TASK} vor dem Übernehmen", f"Ganze Suiten nach dem Rebase: {repos} …")
    if SUITES:
        check = test_gate.apply_check(
            WS, tid, _suites(), identity, about=_about(task),
            say=lambda text: _notify_task(tid, f"{suites.RUN_TASK} vor dem Übernehmen", text),
            on_run=on_run)
    # What the branch changes, read before the live branch moves: the ✅ card
    # offers a deploy only when there is something a service could use.
    deploy: dict[str, list[str]] | None = None
    try:
        workspace.commit(WS, tid, f"Task #{tid}: letzte Änderungen vor dem Übernehmen", identity)
        deploy = test_gate.deploy_files(WS, tid)
    except Exception:  # noqa: BLE001 — unknown: the card keeps offering the deploy
        log.exception("[task %s] changed files not readable", tid)

    def remember(st: dict) -> None:
        """Every repo this task ever had to deploy, noted before anything
        moves: a second apply sees only what the first one left. None =
        unknown, and stays that way (tasks/autoclose.py)."""
        known = st.get("deploy_all", None if st.get("applied") else [])
        st["deploy_all"] = None if known is None or deploy is None else sorted({*known, *deploy})
    workspace.update_state(WS, tid, remember)
    images = {}
    if deploy:
        try:
            images = {n: s["image"] for n, s in release_watch.services(_service_roots()).items()}
        except Exception as e:  # noqa: BLE001 — then a cached build counts as old, and the stage says why
            log.info("[task %s] images before the apply not noted: %s", tid, e)
    caller = suites.caller("apply", tid, on_wait=lambda ahead: _notify_task(
        tid, f"{suites.RUN_TASK} wartet", f"Vorher läuft noch: {ahead}"))
    if workspace.APPLY_MODE == "pr":
        title = f"{task.get('title') or f'Task #{tid}'}"
        body = (f"{(task.get('details') or '').strip()[:4000]}\n\n"
                f"_Entwurf von agent-team (Task #{tid}), Branch `{workspace.branch(tid)}`._").strip()
        with caller:
            out = workspace.publish_pr(WS, tid, title, body, identity, check=check)
    else:
        with caller:
            out = workspace.apply(WS, tid, identity, check=check)
    extra = {"applied": out, "applied_at": _now_iso()} if out else None
    if extra and deploy is not None:
        extra["deploy_repos"] = list(deploy)
    if extra and deploy:      # since when each file is live, and what the services ran on before (affected.py)
        extra["deploy_files"] = _live_since(tid, deploy, extra["applied_at"])
        extra["deploy_images"] = images
    try:
        workspace.write_state(WS, tid, extra)
    except Exception:  # noqa: BLE001 — it IS applied: never report that as a failure
        log.exception("[task %s] applied, but its state is not readable", tid)
        if extra:
            test_gate.save(WS, tid, **extra)
    return out


def _resolve_for_apply(tid: int, identity: dict) -> None:
    """The conflict that stopped "Übernehmen" is resolved as before a release
    (``_sync_live``). Runs in the apply's own thread, so with its own event
    loop. Raises GitError when it did not work; the live checkout has not moved."""
    try:
        task, stages = tasks_api.get_task(tid), tasks_api.list_stages(tid)
        if not task or not stages:
            raise workspace.GitError("Task oder Stufen nicht lesbar")
        # Its log goes to the last stage: every event needs a stage to belong to.
        err = asyncio.run(_sync_live(task, stages, f"stage_{max(int(s['seq']) for s in stages)}", identity,
                                     "Beim Übernehmen: der Live-Branch hat sich seit dem Task geändert."))
    except workspace.GitError:
        raise
    except Exception as e:  # noqa: BLE001 — nothing has moved yet, so never "Stand unklar"
        log.exception("[task %s] conflict not resolved", tid)
        raise workspace.GitError(f"Konflikt mit dem Live-Branch nicht aufgelöst ({type(e).__name__}: {e})") from e
    if err:
        raise workspace.GitError(err)


def _apply_resolving(tid: int, identity: dict) -> list[str]:
    """``_apply_branch``; a conflict with the live branch is resolved and the
    apply repeated, so the test gate sees the combined state. Twice at most:
    the live branch can move again while the suites run."""
    for _ in range(2):
        try:
            return _apply_branch(tid, identity)
        except workspace.Conflict as e:
            log.info("[task %s] apply: %s", tid, e)
            _apply_step(tid, "conflict")
            _resolve_for_apply(tid, identity)
            _apply_step(tid, "")
    return _apply_branch(tid, identity)


def _live_since(tid: int, changed: dict[str, list[str]], now: str) -> dict[str, str]:
    """Path below the project's folder -> since when the task's change of it is
    live: what the state knows, and ``changed`` (test_gate.deploy_files) as of ``now``."""
    return {**(workspace.read_state(WS, tid).get("deploy_files") or {}),
            **{f if repo == "." else f"{repo}/{f}": now for repo, files in changed.items() for f in files}}


def _note_reviewed(tid: int, passed: bool) -> None:
    """At the end of the final review, for the web app: it decides from the
    task's state whether the release may start by itself (tasks/autorelease.py).
    The branch as the review saw it, which may have taken in the live branch
    first; and the ``services`` that contain the change, None = could not tell."""
    try:
        try:
            files = _live_since(tid, test_gate.deploy_files(WS, tid), _now_iso())
            seen = sorted(affected.look(files, _service_roots(), down=True))
        except Exception as e:  # noqa: BLE001
            log.warning("[task %s] services that will contain the change unknown: %s", tid, e)
            seen = None
        workspace.write_state(WS, tid, {"services": seen})
        if passed:
            workspace.update_state(WS, tid, lambda st: st.pop("merge_unseen", None))
    except Exception:  # noqa: BLE001 — never lose the review's result over this
        log.exception("[task %s] state after the final review not written", tid)


def _containing(tid: int) -> dict[str, dict]:
    """The running services that contain what the task brought into the live
    checkout (affected.py). A help, no gate: {} when it cannot be told."""
    st = workspace.read_state(WS, tid)
    try:
        return affected.look(st.get("deploy_files") or {}, _service_roots(), st.get("deploy_images"))
    except Exception as e:  # noqa: BLE001
        log.warning("[task %s] services that contain the change unknown: %s", tid, e)
        return {}


def _left_behind(tid: int, section: str) -> dict:
    """What a release that passes leaves on the old code (``affected.left``)."""
    res = stage_result.parse_stage_result(section)
    return affected.left(_containing(tid), res.not_rolled_out) if res.verdict == "pass" else {}


def _coming_along(tid: int, names: list[str]) -> tuple[dict, dict]:
    """For the card that asks to open locked services: (what a new build brings
    in, also of other tasks; where the live checkout stands now)."""
    try:
        got = affected.along(names, _service_roots(), CWD)
    except Exception as e:  # noqa: BLE001 — the card then says so
        log.warning("[task %s] what a build of %s brings in is unknown: %s", tid, names, e)
        got = {"commits": [], "since": "", "unknown": names}
    heads = got.pop("heads", {})
    return {**got, "commits": got["commits"][:200]}, heads


def _agreed_file(tid: int, seq: int) -> Path:
    return Path(_control_dir()) / "releases" / f"{tid}-{seq}.agreed.json"


def _agreed(tid: int, seq: int) -> dict:
    """``heads``: where the live checkout stood when the user was asked to open
    locked services; ``held``: their answer to the agent that the app's own
    question came in front of."""
    try:
        got = json.loads(_agreed_file(tid, seq).read_text(encoding="utf-8"))
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError, RuntimeError):
        return {}


def _note_agreed(tid: int, seq: int, heads: dict | None, open_: bool, held: dict | None) -> None:
    """After a result went out. ``heads`` None = it asked for no locked service.
    A question for another one (``open_`` = some are open already) leaves the
    older mark: what came in between, they were not asked about for the first."""
    old = _agreed(tid, seq)
    if heads is None:
        heads = old.get("heads")
    elif open_ and held is None:
        heads = {**heads, **(old.get("heads") or {})}
    if (new := {k: v for k, v in (("heads", heads), ("held", held)) if v is not None}) != old:
        path = _agreed_file(tid, seq)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(new), encoding="utf-8")
        tmp.replace(path)


def _more_than_agreed(tid: int, seq: int, names: list[str]) -> str:
    """The question for the user when more would come into the services they
    opened than the card had named; "" = it is still the same. What this task
    itself committed since then is no news."""
    new: list[dict] | None = None
    try:
        new = [c for c in affected.came(_agreed(tid, seq)["heads"], CWD) if not re.match(rf"Task #{tid}\b", c["subject"])]
        if not new:
            return ""
    except Exception as e:  # noqa: BLE001 — in doubt the user is asked
        log.warning("[task %s] what came in since the go-ahead is unknown: %s", tid, e)
    return test_gate.stage_output(
        "needs_input", "Seit der Freigabe ist etwas dazugekommen." if new else "Was seit der Freigabe dazukam, ist unklar.",
        questions=["Seit deiner Freigabe ist noch etwas in den Live-Ordner gekommen, das mit eingebaut würde. Trotzdem freigeben?" if new else
                   "Ob seit deiner Freigabe noch etwas in den Live-Ordner gekommen ist, ließ sich nicht feststellen. Trotzdem freigeben?"],
        background=("Neu dazugekommen: " + "; ".join(f"{c['repo']}: {c['subject']}" for c in new[:10])
                    + (f" und {len(new) - 10} weitere" if len(new) > 10 else "") + ". " if new else "")
                   + "Bis du antwortest, ist an diesen Diensten nichts geändert, was du nicht schon freigegeben hattest.",
        unlock=names)


def _ask_about_services(tid: int, section: str) -> str | None:
    if not (old := _left_behind(tid, section).get("old")):
        return None
    return pipeline.SERVICES_AGAIN.format(rows="\n".join(f"- `{n}`: {why}" for n, why in sorted(old.items())),
                                          marker=pipeline.STAGE_RESULT_MARKER)


def _questions_back(tid: int, *, release: bool) -> "callable[[str], str | None]":
    """What the worker asks about a finished result, each once: what a rollout
    left out, and answers for the user that promise more than a tap does. Both
    can come up in one run: a stage whose answers went back may pass instead."""
    looks = {"answers": lambda section: pipeline.ask_about_answers(section, release=release)}
    if release:
        looks["services"] = lambda section: _ask_about_services(tid, section)

    def ask(section: str) -> str | None:
        for name, look in list(looks.items()):
            if text := look(section):
                del looks[name]
                return text
        return None
    return ask


def _our_services(task: dict, stage: dict) -> set[str] | None:
    """The services this release may have changed: those its goal names, those
    started from the task's repos, those that contain its change, running or
    not. None = unknown, then all."""
    roots, st = _service_roots(), workspace.read_state(WS, task["id"])
    files = st.get("deploy_files") or {}
    repos = {*(task.get("repos") or []), *(f.split("/")[0] for f in files)}
    named = set(re.findall(r"[\w.-]*\w", stage.get("goal") or ""))
    try:
        return {*(n for n, s in release_watch.services(roots).items()
                  if (affected.rel(s["dir"], roots) or "").split("/")[0] in repos or named & {n, s["service"]}),
                *affected.look(files, roots, st.get("deploy_images"), down=True)}
    except Exception as e:  # noqa: BLE001
        log.warning("[task %s] services of its repos unknown: %s", task["id"], e)
        return None


def _service_roots() -> list[str]:
    """Where the project's services are started from (compose label)."""
    return [os.environ.get("WORKER_HOST_ROOT") or "", CWD]


def _control_dir() -> str:
    if not monitor_control.CONTROL_DIR:
        raise RuntimeError("kein Kontrollordner")
    return str(monitor_control.CONTROL_DIR)


def _live_untouched(e: Exception) -> bool:
    """The error says itself what happened; everything else (a git call cut
    off, a disk error, a bug) can have stopped half way."""
    return isinstance(e, workspace.GitError) and not isinstance(e, workspace.GitTimeout)


def _notify_task(tid: int, title: str, text: str, buttons: list | None = None, *, once: bool = False) -> bool:
    """Waits while the web app restarts; ``once`` for callers that must not block."""
    body = {"title": title[:200], "text": text[:3500] or title, "source": "pipeline"}
    if buttons:
        body["buttons"] = buttons
    req = urllib.request.Request(f"{_api_url}/api/notify/task-{PROJECT_ID}-{tid}",
                                 data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        def send() -> None:
            urllib.request.urlopen(req, timeout=20).close()
        send() if once else tasks_api.when_back(send)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("[task %s] chat notice failed: %s", tid, e)
        return False


_applying: set[int] = set()
_cut_off_tried: dict[int, float] = {}


def _apply_marker(tid: int) -> Path:
    """Exists while "Übernehmen" of the task runs. Still there without a run:
    a restart cut it off."""
    return WS.control / "worktrees" / f"{tid}.applying"


def _apply_step(tid: int, step: str) -> None:
    """What the running "Übernehmen" does (conflict | tests), written into its
    marker for the chat's spinner (tasks/mirror.apply_step)."""
    if tid not in _applying:
        return   # a release stage applies its branch itself; its task shows as running
    try:
        _apply_marker(tid).write_text(step)
    except OSError as e:
        log.warning("[task %s] apply marker: %s", tid, e)


def _report_cut_off_applies() -> None:
    """Tell the user when their "Übernehmen" died with the worker. It is never
    resumed: stage agents can write the control dir, so a marker proves no
    click (triggers.py)."""
    for f in sorted((WS.control / "worktrees").glob("*.applying")):
        if not re.fullmatch(r"[0-9]{1,9}", f.stem) or int(f.stem) in _applying or f.is_symlink() or not f.is_file():
            continue
        tid, now = int(f.stem), time.time()
        if now - _cut_off_tried.get(tid, 0.0) < 60:
            continue
        _cut_off_tried[tid] = now
        told = _notify_task(tid, "✗ Übernehmen durch einen Neustart abgebrochen",
                            "Der Worker wurde neu gestartet, bevor „Übernehmen“ fertig war. Bitte tippe noch einmal "
                            "darauf. Was schon übernommen ist, wird dabei übersprungen.",
                            [[{"label": "Erneut übernehmen", "data": f"apply:{tid}"}]], once=True)
        if told or now - f.stat().st_mtime > 86400:
            f.unlink(missing_ok=True)


def _handle_apply(tid: int) -> None:
    try:
        _apply_marker(tid).parent.mkdir(parents=True, exist_ok=True)
        _apply_marker(tid).touch()
    except OSError as e:
        log.warning("[task %s] apply marker: %s", tid, e)
    try:
        if test_gate.read_state(WS, tid).get("apply_failed"):
            test_gate.save(WS, tid, apply_failed=None)
        out = _apply_resolving(tid, git_identity.stage(PROJECT_ID, "lead"))
        if out and workspace.APPLY_MODE == "pr":
            _notify_task(tid, "⇢ Draft-PR bereit", "\n".join(out) + "\n\nGepusht, PR als Entwurf. "
                         "Review und Merge machst du auf GitHub; danach räumt der Worker den Arbeitsordner auf.",
                         [[{"label": "Abschließen – Chat archivieren", "data": f"archive:{tid}"}]])
        elif out:
            deploy = test_gate.read_state(WS, tid).get("deploy_repos")
            finish = [{"label": "Abschließen – Chat archivieren", "data": f"archive:{tid}"}]
            if deploy == []:
                _notify_task(tid, "⇢ Übernommen", "\n".join(out) + "\n\nLokal gemergt, kein Push. Nichts zu "
                             "deployen: nur Doku, Tests oder Notizen geändert.", [finish])
            else:
                where = f" Geändert: {', '.join(deploy)}." if deploy else ""
                label = "Deployen lassen" if deploy else "Deployen lassen (falls nötig)"
                _notify_task(tid, "⇢ Übernommen",
                             "\n".join(out) + f"\n\nLokal gemergt — noch nicht deployt, kein Push.{where}",
                             [[{"label": label, "data": f"deploy:{tid}"}], finish])
        else:
            _notify_task(tid, "Nichts zu übernehmen",
                         f"Branch {workspace.branch(tid)} hat nichts, was nicht schon im Live-Ordner ist.",
                         [[{"label": "Abschließen – Chat archivieren", "data": f"archive:{tid}"}]])
    except Exception as e:  # noqa: BLE001 — whatever it is, the user tapped and gets an answer
        log.warning("[task %s] apply failed: %s", tid, e, exc_info=not isinstance(e, workspace.GitError))
        ask = [{"label": "Lead soll das klären", "data": f"askfix:{tid}"}]
        again = [{"label": "Erneut übernehmen", "data": f"apply:{tid}"}]
        if isinstance(e, test_gate.SuiteRed):
            _notify_task(tid, "✗ Nicht übernommen: Tests rot",
                         f"{str(e)[:2800]}\n\nGeprüft wurde genau der Stand, der übernommen würde (nach dem Rebase auf "
                         "den Live-Branch). Der Live-Ordner ist unverändert. Der Lead kann die Reparatur anstoßen; "
                         "danach erneut übernehmen.", [ask, again])
        elif isinstance(e, test_gate.NotMeasured):
            try:   # the autopilot may repeat the tap (tasks/retests.py)
                test_gate.save(WS, tid, apply_failed={"at": _now_iso(), "kind": "unmeasured"})
            except Exception:  # noqa: BLE001 — the user still gets the answer below
                log.exception("[task %s] cut-off apply not noted", tid)
            hint = ("Zweimal dasselbe Zeitlimit: wahrscheinlich hängt ein Test oder ist viel zu langsam. Der Lead kann "
                    "das klären." if e.hung else
                    "Das ist kein Testfehler, sondern ein Problem der Ausführung (Speicher, Docker, überlasteter "
                    "Rechner). Ist es behoben: erneut übernehmen, dann wird neu gemessen.")
            _notify_task(tid, "✗ Nicht übernommen: Tests ohne Ergebnis",
                         f"{str(e)[:2800]}\n\n{hint} Der Live-Ordner ist unverändert.",
                         [ask, again] if e.hung else [again, ask])
        elif _live_untouched(e):
            _notify_task(tid, "✗ Übernehmen fehlgeschlagen",
                         f"{str(e)[:2800]}\n\nDer Live-Ordner ist unverändert (außer den oben als übernommen genannten "
                         "Repos). Der Lead kann prüfen, woran es liegt (lokale Änderungen im Live-Ordner, Konflikt) "
                         "und was zu tun ist. Ist das Hindernis weg: erneut übernehmen.", [ask, again])
        else:
            _notify_task(tid, "✗ Übernehmen abgebrochen — Stand unklar",
                         f"Unerwarteter Fehler ({type(e).__name__}): {str(e)[:2500]}\n\nOb schon etwas im Live-Ordner "
                         "angekommen ist, weiß ich nicht. Bitte erst prüfen lassen, dann erneut übernehmen (was schon "
                         "übernommen ist, wird dabei übersprungen).", [ask, again])
    finally:
        try:
            _apply_marker(tid).unlink(missing_ok=True)
        except OSError as e:
            log.warning("[task %s] apply marker: %s", tid, e)
        _applying.discard(tid)


_ws_sweep_last = 0.0


def _workspace_tick() -> None:
    """"Übernehmen" taps (worktrees/<id>.apply from the web app, triggers.py)
    and the sweep that removes workspaces of finished / closed / deleted tasks."""
    global _ws_sweep_last
    if WS is None or WS.control is None:
        return
    _guarded("cut-off applies", _report_cut_off_applies)
    for f in (WS.control / "worktrees").glob("*.apply") if triggers.WORKER_DIR else []:
        if triggers.drop_stale(f) and f.stem.isdigit():
            threading.Thread(target=_notify_task, daemon=True, name=f"apply-dropped-{f.stem}", args=(
                int(f.stem), "Auftrag verworfen", triggers.DROPPED_NOTE.format(what="Übernehmen"))).start()
    reqs = triggers.worker_dir(WS.control) / "worktrees"
    for f in sorted(reqs.glob("*.apply")) if reqs.is_dir() else []:
        try:
            tid = int(f.stem)
        except ValueError:
            if not triggers.WORKER_DIR:
                f.unlink(missing_ok=True)
            continue
        if tid in _in_flight_stage_tasks or tid in _applying:
            continue  # a stage is still writing / already applying; next poll
        if not triggers.take(f, lambda stamp, tid=tid: tasks_api.apply_taken(tid, stamp)):
            continue
        # In its own thread: the test gate may run whole suites for minutes.
        _applying.add(tid)
        threading.Thread(target=_handle_apply, args=(tid,), daemon=True, name=f"apply-{tid}").start()
    if time.monotonic() - _ws_sweep_last < 600:
        return
    _ws_sweep_last = time.monotonic()
    for tid in workspace.task_ids(WS):
        if tid in _in_flight_stage_tasks or tid in _in_flight_plans or tid in _applying:
            continue
        try:
            task = tasks_api.get_task(tid)
            if task is None or task.get("status") == "closed":
                workspace.cleanup(WS, tid, drop_branch=True)
                log.info("[task %s] workspace removed (task %s)", tid, "deleted" if task is None else "closed")
                _gc_queue.add(tid)
            elif task.get("status") == "done" and workspace.APPLY_MODE == "pr":
                prs = workspace.pr_states(WS, tid)
                if prs and all(v in ("MERGED", "CLOSED") for v in prs.values()):
                    workspace.write_state(WS, tid, {"prs": prs})
                    if workspace.cleanup(WS, tid, drop_branch=True, force=False):
                        log.info("[task %s] workspace removed (done, PRs %s)", tid, prs)
                        _gc_queue.add(tid)
                    else:
                        _gc_kept(tid)
            elif task.get("status") == "done" and not workspace.state(WS, tid)["pending"]:
                workspace.write_state(WS, tid)
                if workspace.cleanup(WS, tid, force=False):
                    log.info("[task %s] workspace removed (done, merged)", tid)
                    _gc_queue.add(tid)
                else:
                    _gc_kept(tid)
        except Exception as e:  # noqa: BLE001
            log.warning("[task %s] workspace sweep: %s", tid, e)


# ---- Docker cleanup (docker_gc.py) ------------------------------------------

_gc_queue: set[int] = set()        # finished tasks whose Docker objects are due
_gc_kept_said: set[int] = set()
_gc_lock = threading.Lock()
_gc_last_collect = 0.0


def _gc_dir() -> Path:
    return docker_gc.gc_dir(monitor_control.CONTROL_DIR)


def _gc_log() -> docker_gc.GcLog:
    return docker_gc.GcLog(_gc_dir() / "gc.log")


def _gc_kept(tid: int) -> None:
    """A done task's worktree has changes `git worktree remove` refuses to
    drop: kept, said once per worker run."""
    if tid in _gc_kept_said:
        return
    _gc_kept_said.add(tid)
    _gc_log()("WARN", f"Task {tid}: Arbeitsordner behalten — ungesicherte Änderungen im Worktree "
                      f"({WS.ws(tid) if WS else '?'}), bitte selbst prüfen")


def _gc_snapshot(tid: int, role_id: str) -> None:
    if GC.mode == "off":
        return
    try:
        got = docker_gc.snapshot(_gc_dir() / "rollback.jsonl", PROJECT_ID, tid, role_id)
        _gc_log()("INFO", f"Task {tid}: {len(got)} Rollback-Stand/Stände vor dem Deploy registriert")
    except Exception as e:  # noqa: BLE001 — never stop a release over this
        _gc_log()("WARN", f"Task {tid}: Rollback-Stände nicht registriert: {e}")


def _gc_task_open(tid: int) -> bool:
    """True unless the task is done/closed; unreadable raises (keep all)."""
    try:
        t = tasks_api.get_task(tid)
    except Exception as e:  # noqa: BLE001
        raise docker_gc.Unreadable(f"Task {tid}: Status nicht lesbar: {e}") from e
    if t is None or not t.get("status"):
        raise docker_gc.Unreadable(f"Task {tid}: kein Status")
    if t["status"] not in ("done", "closed"):
        return True
    if WS is not None and workspace.worktrees(WS, tid):
        st = workspace.state(WS, tid)
        if st["pending"] or any(r.get("dirty") or r.get("error") for r in st["repos"].values()):
            return True      # commits not taken over / uncommitted changes
    return False


def _gc_roots() -> list[Path]:
    root = WS.main_root if WS is not None else Path(CWD)
    return [root] + [root / r for r in workspace.sub_repos(root)] if root.is_dir() else []


def _gc_run(tids: set[int], daily: bool) -> None:
    glog = _gc_log()
    try:
        inv = docker_gc.inventory()
        protect = docker_gc.Protect(docker_gc.load_register(_gc_dir() / "rollback.jsonl"),
                                    docker_gc.doc_mentions(_gc_roots()))
        usage = docker_gc.load_usage(_gc_dir() / "usage.json")
    except docker_gc.Unreadable as e:
        glog("WARN", f"nichts entfernt: {e}")
        return
    if daily:
        tids = tids | docker_gc.task_ids(inv, PROJECT_ID)
    removed = 0
    for tid in sorted(tids):
        try:
            if _gc_task_open(tid):
                continue
        except docker_gc.Unreadable as e:
            glog("WARN", f"Task {tid}: nichts entfernt: {e}")
            continue
        plan = docker_gc.task_plan(inv, PROJECT_ID, tid, CONFIRM_ROLES, protect, keep_s=GC.keep_s)
        if not plan.actions and not plan.notes:
            continue
        removed += len(docker_gc.execute(plan, GC.mode, glog))
    if not daily:
        return
    removed += len(docker_gc.execute(docker_gc.scout_plan(inv, PROJECT_ID), GC.mode, glog))
    plan = docker_gc.Plan()
    if GC.images != "off":
        plan = docker_gc.image_plan(inv, PROJECT_ID, usage, protect, _gc_task_open, keep_s=GC.keep_s)
    plan.notes += docker_gc.unlabeled(inv, PROJECT_ID)
    if WS is not None:
        plan.notes += docker_gc.leftover_folders(WS.wt_root, set(workspace.task_ids(WS)))
    images = len(docker_gc.execute(plan, GC.images, glog))
    glog("INFO", f"Tageslauf fertig: {removed} Task-Objekt(e) ({GC.mode}), {images} alte Images ({GC.images})")
    disk = WS.main_root if WS is not None else Path(CWD)
    try:
        warn = docker_gc.disk_warning(disk, GC.disk_warn_pct,
                                      [d for d in (disk, WS.wt_root if WS else None) if d is not None])
    except OSError as e:
        warn = None
        glog("WARN", f"Plattenbelegung nicht lesbar: {e}")
    if warn:
        glog("WARN", warn[0])
    if warn and GC.channel:      # the only thing the chat hears; the rest is in gc.log
        try:
            scouts._notify_patient(_api_url, GC.channel, warn[0], warn[1][:3500], "docker-gc", "warn")
        except Exception as e:  # noqa: BLE001
            glog("WARN", f"Meldung an {GC.channel} fehlgeschlagen: {e}")


def _gc_daily_due(now: float) -> bool:
    stamp = _gc_dir() / "daily.stamp"
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    if time.localtime(now).tm_hour < GC.hour:
        return False
    try:
        if stamp.read_text().strip() == today:
            return False
    except OSError:
        pass
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(today)
    return True


def _gc_job(tids: set[int], collect: bool, daily: bool) -> None:
    try:
        if collect:
            try:
                docker_gc.collect(_gc_dir() / "usage.json", docker_gc.containers(docker_gc._run))
            except docker_gc.Unreadable as e:
                _gc_log()("WARN", f"Sammler: {e}")
        if tids or daily:
            _gc_run(tids, daily)
    except Exception:  # noqa: BLE001
        log.exception("docker gc failed")
    finally:
        _gc_lock.release()


def _docker_gc_tick() -> None:
    """Collector at least hourly, finished tasks as they come, a full run once
    a day; all in one background thread, never two at once."""
    global _gc_last_collect
    if GC.mode == "off" or monitor_control.CONTROL_DIR is None:
        _gc_queue.clear()
        return
    now = time.time()
    collect = now - _gc_last_collect >= 1800
    if not (collect or _gc_queue) or not _gc_lock.acquire(blocking=False):
        return
    try:
        daily = _gc_daily_due(now)
    except OSError as e:
        log.warning("docker gc: daily stamp: %s", e)
        daily = False
    if collect:
        _gc_last_collect = now
    tids = set(_gc_queue)
    _gc_queue.difference_update(tids)
    threading.Thread(target=_gc_job, args=(tids, collect, daily), daemon=True, name="docker-gc").start()


def _live_root() -> Path:
    return WS.main_root if WS is not None else Path(os.environ.get("WORKER_HOST_ROOT") or CWD)


def _live_notify(title: str, text: str, level: str) -> None:
    scouts._notify_patient(_api_url, LIVE_SUITES["channel"], title, text[:3500], "test-suites", level)


LIVE = live_run.LiveRun(
    monitor_control.CONTROL_DIR, _live_root, lambda: _suites(), LIVE_SUITES["hour"], LIVE_SUITES["channel"],
    _live_notify, lambda: draining(), test_gate.is_test) if monitor_control.CONTROL_DIR else None


def _live_suites_tick(bg: set) -> None:
    """Daily: the whole suites on the live checkout; red goes to the channel (live_run.py)."""
    job = LIVE.tick() if LIVE is not None else None
    if job is not None:
        bg.add(asyncio.create_task(asyncio.to_thread(job)))


# ---- Concurrency state (module-global, accessed only from poll_loop) ------

# Set of task IDs currently being refined / executed, to keep us from
# double-claiming a row before the API's status flip propagates back.
_in_flight_refines: set[int] = set()
# Each entry is a tuple (task_id, frozenset_of_repos | None). None means
# "unknown scope" — task had no sub-repos selected. A None entry holds an
# implicit global lock against any other execute starting.
_execute_slots: list[tuple[int, frozenset[str] | None]] = []
# Pipeline runs. Orchestrator runs and advise stages are read-only and share
# the refine cap; implement stages take an execute slot (per-sub-repo lock)
# for the duration of that stage only — a pipeline can sit idle for hours
# between stages, so holding the repo for the whole pipeline is not an option.
_in_flight_plans: set[int] = set()
_in_flight_advise: set[tuple[int, int]] = set()   # (task_id, seq)
_in_flight_stage_tasks: set[int] = set()
_in_flight_roles: dict[int, str] = {}   # task_id -> role, for the deployer's report
# Release stages (confirm roles) bring the task's repos into the live
# checkout and deploy. Two releases may run at once only when both name their
# repos and the sets are disjoint (only those repos are task worktrees; the
# rest of the workspace links to the live checkout). A task without repos
# releases alone.
_release_slots: dict[int, tuple[int, frozenset[str] | None]] = {}   # task_id -> (seq, repos)
_release_wait_noted: set[tuple[int, int]] = set()  # waits already posted


def _readonly_slots_used() -> int:
    return len(_in_flight_refines) + len(_in_flight_plans) + len(_in_flight_advise)


# ---- Periodic CLI refresh -------------------------------------------------
# The entrypoint upgrades both agent CLIs at container start, but a bridge
# that stays up for weeks keeps the CLI it booted with (it sat on 2.1.270
# for ten days while Opus 5.5 needed 2.1.280+). So the worker re-runs the
# same cli-upgrade.sh every WORKER_CLI_REFRESH_H hours — only while nothing
# is in flight, because a session that is mid-run keeps the binary it
# loaded anyway and we'd rather not race an install against a spawn.
# 0 disables. Each `claude`/`codex` spawn resolves the binary afresh, so an
# upgrade reaches the next task without a restart.
CLI_REFRESH_H = float(os.environ.get("WORKER_CLI_REFRESH_H", "24"))
CLI_UPGRADE_SCRIPT = os.environ.get("WORKER_CLI_UPGRADE_SCRIPT", "/app/cli-upgrade.sh")
_cli_refresh_last = 0.0
_cli_refresh_running = False


def _worker_idle() -> bool:
    return (
        _readonly_slots_used() == 0
        and not _execute_slots
        and not _in_flight_stage_tasks
    )


async def _maybe_refresh_clis(now: float) -> None:
    """Fire-and-forget CLI upgrade when due and idle (see above)."""
    global _cli_refresh_last, _cli_refresh_running
    if CLI_REFRESH_H <= 0 or _cli_refresh_running:
        return
    if now - _cli_refresh_last < CLI_REFRESH_H * 3600:
        return
    if not _worker_idle() or not os.path.exists(CLI_UPGRADE_SCRIPT):
        return
    _cli_refresh_running = True
    _cli_refresh_last = now
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", CLI_UPGRADE_SCRIPT,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=900)
        except asyncio.TimeoutError:
            proc.kill()
            log.warning("cli refresh timed out after 15 min — killed")
            return
        for line in (err or b"").decode("utf-8", "replace").splitlines():
            if line.strip():
                log.info("cli refresh: %s", line.strip())
        if proc.returncode != 0:
            log.warning("cli refresh exited %s (keeping installed CLIs)", proc.returncode)
    except Exception as exc:  # noqa: BLE001 — never let this take the loop down
        log.warning("cli refresh failed: %r", exc)
    finally:
        _cli_refresh_running = False


def _can_acquire_execute(task: dict, isolated: bool = False) -> bool:
    """Per-sub-repo gate. Returns True iff `task` can start executing
    without colliding with anything already in flight. A stage in its own
    worktree collides with nothing — only the cap applies."""
    if len(_execute_slots) >= MAX_PARALLEL_EXECUTES:
        return False
    if isolated:
        return True
    new_repos: frozenset[str] = frozenset(task.get("repos") or [])
    if not new_repos:
        # New task has unknown scope — it can only run alone.
        return not _execute_slots
    for _tid, claimed in _execute_slots:
        if claimed is None:
            # An in-flight unknown-scope execute holds everything.
            return False
        if new_repos & claimed:
            return False
    return True


def _start_readonly(task: dict, slots: set[int], run) -> asyncio.Task:
    """Start a refine or plan run. Its slot is taken here, not in the
    coroutine: the next candidate of the same poll pass has to see it."""
    slots.add(task["id"])
    return asyncio.create_task(run(task))


async def _run_refine_slot(task: dict) -> None:
    tid = task["id"]
    try:
        await refine_one(task)
    except Exception:
        log.exception("[task %s] refine background failed", tid)
    finally:
        _in_flight_refines.discard(tid)


async def _run_plan_slot(task: dict) -> None:
    tid = task["id"]
    try:
        await plan_one(task)
    except Exception:
        log.exception("[task %s] plan background failed", tid)
    finally:
        _in_flight_plans.discard(tid)


def _release_repos(task: dict) -> frozenset[str] | None:
    repos = frozenset(str(r) for r in task.get("repos") or [] if str(r).strip() not in ("", "."))
    return repos or None


def _release_blocker(tid: int, repos: frozenset[str] | None = None) -> int | None:
    """Another task whose release stage is in flight and shares a repo with
    this one (``repos`` None = all repos: waits for any release)."""
    for other, (_seq, held) in _release_slots.items():
        if other != tid and (repos is None or held is None or repos & held):
            return other
    return None


def _claim_stage_slot(task: dict, stage: dict, isolated: bool = False):
    """Take the stage's slots synchronously, before its coroutine is
    scheduled — so a second candidate in the same poll pass sees them."""
    tid, seq = task["id"], int(stage["seq"])
    implement = stage.get("kind") == pipeline.KIND_IMPLEMENT
    repos: frozenset[str] | None = frozenset() if isolated else (frozenset(task.get("repos") or []) or None)
    slot = (tid, repos)
    _in_flight_stage_tasks.add(tid)
    _in_flight_roles[tid] = str(stage.get("role") or "")
    if implement:
        _execute_slots.append(slot)
    else:
        _in_flight_advise.add((tid, seq))
    if stage.get("role") in CONFIRM_ROLES:
        _release_slots[tid] = (seq, _release_repos(task))
    return slot, implement


def _release_stage_slot(task: dict, stage: dict, slot, implement: bool) -> None:
    tid, seq = task["id"], int(stage["seq"])
    _in_flight_stage_tasks.discard(tid)
    _in_flight_roles.pop(tid, None)
    if implement:
        try:
            _execute_slots.remove(slot)
        except ValueError:
            pass
    else:
        _in_flight_advise.discard((tid, seq))
    if (_release_slots.get(tid) or (None,))[0] == seq:
        del _release_slots[tid]
    _release_wait_noted.discard((tid, seq))


def _stage_order(cand: tuple) -> tuple:
    """Order of the stages waiting for a slot: releases first (the user
    approved them, and every hour they wait the live branch moves further
    away from the reviewed state), then by priority and age."""
    task, _stages, stage = cand
    return (0 if stage.get("role") in CONFIRM_ROLES else 1, task["prio"], task["updated_at"])


async def _run_stage_slot(task: dict, stage: dict, isolated: bool = False, claimed=None) -> None:
    slot, implement = claimed or _claim_stage_slot(task, stage, isolated)
    try:
        await stage_one(task, stage)
    except Exception:
        log.exception("[task %s] stage %s background failed", task["id"], stage["seq"])
    finally:
        _release_stage_slot(task, stage, slot, implement)


async def _note_release_wait(task: dict, stage: dict, other: int) -> None:
    """Say once in the stage log (and so in the task chat) why a released
    stage does not start yet."""
    key = (task["id"], int(stage["seq"]))
    if key in _release_wait_noted:
        return
    _release_wait_noted.add(key)
    log.info("[task %s] release stage %s waits for task %s", key[0], key[1], other)
    await _safe_append(key[0], f"stage_{key[1]}", _event(
        "text", text=f"⏳ Wartet auf den laufenden Release von #{other} — startet danach von selbst."))


# ---- Auto-retry after a re-login or a usage-limit reset --------------------
# A stage that failed because the Claude login had expired runs again once
# the credentials file changed after the failure (the user logged in again,
# or a token refresh succeeded) — once per login, since a repeat failure is
# newer than the file. A stage parked at the usage limit runs again after
# the reset time its notice named, else one probe per LIMIT_PROBE_MIN; a
# probe that hits the limit again simply parks the task again.
AUTO_RETRY = os.environ.get("WORKER_AUTO_RETRY", "1") == "1"
AUTO_RETRY_EVERY_S = 60.0
LIMIT_PROBE_S = float(os.environ.get("WORKER_LIMIT_PROBE_MIN", "60")) * 60
_auto_retry_last = 0.0
_limit_probe: dict = {"tid": None, "at": 0.0}


def _ts(iso: str | None) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else 0.0
    except ValueError:
        return 0.0


def _halted_stage(stages: list[dict]) -> dict | None:
    """The failed stage the task stopped at (no later stage got past it)."""
    for i, s in enumerate(stages):
        if s.get("status") == "failed" and not any(
                t.get("status") in ("done", "skipped", "running") for t in stages[i + 1:]):
            return s
    return None


def _reset_due(error: str, failed_at: float) -> float | None:
    """Epoch of the reset time named in a stored limit error, the first such
    clock time after the failure."""
    i = (error or "").find(RESET_NOTE)
    if i < 0 or failed_at <= 0:
        return None
    try:
        h, m = (int(x) for x in error[i + len(RESET_NOTE):i + len(RESET_NOTE) + 5].split(":"))
    except ValueError:
        return None
    base = datetime.fromtimestamp(failed_at, _TZ)
    due = base.replace(hour=h, minute=m, second=0, microsecond=0)
    if due.timestamp() <= failed_at:
        due += timedelta(days=1)
    return due.timestamp() + 120  # a little slack past the reset


def _limit_probe_allowed(now: float, statuses: dict[int, str]) -> bool:
    """One probe per LIMIT_PROBE_S — unless the last probe got through."""
    tid = _limit_probe["tid"]
    if tid is not None and statuses.get(tid) != "limit_reached":
        return True
    return now - _limit_probe["at"] >= LIMIT_PROBE_S


async def _retry(task: dict, stage: dict, note: str) -> bool:
    tid, seq = task["id"], int(stage["seq"])
    try:
        await asyncio.to_thread(tasks_api.retry_stage, tid, seq)
    except Exception as e:  # noqa: BLE001
        log.warning("[task %s] auto-retry of stage %s refused: %s", tid, seq, e)
        return False
    log.info("[task %s] stage %s retried automatically (%s)", tid, seq, note)
    await _safe_append(tid, f"stage_{seq}", _event("text", text=note))
    return True


async def _retry_plan(task: dict, note: str) -> bool:
    tid = task["id"]
    try:
        await asyncio.to_thread(tasks_api.retry_plan, tid)
    except Exception as e:  # noqa: BLE001
        log.warning("[task %s] auto-retry of planning refused: %s", tid, e)
        return False
    log.info("[task %s] planning retried automatically (%s)", tid, note)
    await _safe_append(tid, "plan", _event("text", text=note))
    return True


async def _auto_retry(now: float) -> None:
    global _auto_retry_last
    if not AUTO_RETRY or now - _auto_retry_last < AUTO_RETRY_EVERY_S:
        return
    _auto_retry_last = now
    wall = time.time()
    creds = claude_login.credentials_mtime()
    failed = await asyncio.to_thread(tasks_api.list_tasks, "failed")
    limited = await asyncio.to_thread(tasks_api.list_tasks, "limit_reached")
    for task in failed:
        if creds is None or claude_login.AUTH_ERROR not in (task.get("error") or ""):
            continue
        if task.get("last_busy_kind") == "plan":
            if creds > _ts(task.get("updated_at")) + 1:
                await _retry_plan(task, "🔁 Claude ist wieder angemeldet — die Planung läuft noch einmal.")
            continue
        stages = await asyncio.to_thread(tasks_api.list_stages, task["id"])
        st = _halted_stage(stages)
        if st and claude_login.AUTH_ERROR in (st.get("error") or "") and creds > _ts(st.get("finished_at")) + 1:
            await _retry(task, st, f"🔁 Claude ist wieder angemeldet — Stufe {st['seq']} läuft noch einmal.")
    statuses = {t["id"]: t["status"] for t in limited}
    for task in sorted(limited, key=lambda t: (t.get("prio", 2), t.get("updated_at") or "")):
        err = task.get("error") or ""
        if "blocked by this account's monthly spend limit" in err:
            continue  # only another model helps — that is the user's choice
        planning = task.get("last_busy_kind") == "plan"
        st = None
        if planning:
            failed_at = _ts(task.get("updated_at"))
        else:
            st = _halted_stage(await asyncio.to_thread(tasks_api.list_stages, task["id"]))
            if not st:
                continue
            failed_at = _ts(st.get("finished_at"))
        due = _reset_due(err, failed_at)
        if due is not None:
            if wall < due:
                continue
        elif wall - failed_at < LIMIT_PROBE_S or not _limit_probe_allowed(now, statuses):
            continue
        note = "🔁 Nutzungslimit sollte vorbei sein — {} läuft noch einmal."
        ok = (await _retry_plan(task, note.format("die Planung")) if planning
              else await _retry(task, st, note.format(f"Stufe {st['seq']}")))
        if ok:
            _limit_probe.update(tid=task["id"], at=now)
            if due is None:
                break  # without a known reset: one probe at a time


def _drain_file() -> Path:
    return monitor_control.CONTROL_DIR / "drain"


def draining() -> bool:
    """``<control>/drain`` exists: a deploy is waiting. Start nothing new
    (stages, plans, refines, retries, "Übernehmen", scouts, live suites),
    let what runs finish — then the restart costs no work. The file belongs
    to this worker process: a fresh start removes it."""
    try:
        return _drain_file().exists()
    except OSError:
        return False


def _in_flight_file() -> Path:
    return monitor_control.CONTROL_DIR / "in-flight.json"


def _write_in_flight() -> None:
    """For the deployer while a deploy waits: what this worker still has to
    finish. Containers alone do not show it: between two queued suites none
    runs. Written only while draining, so the file also says "drain seen".
    ``careful``: release stages and "Übernehmen", which a deploy never cuts off
    by itself; ``tasks``: what to name in the wait message."""
    work = (len(_in_flight_stage_tasks) + len(_in_flight_plans) + len(_in_flight_refines) + len(_in_flight_advise)
            + len(_applying))
    try:
        tmp = _in_flight_file().with_suffix(".tmp")
        tmp.write_text(json.dumps({"at": time.time(), "work": work, "suites": suites.active(),
                                   "careful": len(_release_slots) + len(_applying),
                                   "tasks": [*([t, r] for t, r in sorted(_in_flight_roles.items())),
                                             *([t, "Übernehmen"] for t in sorted(_applying))][:20]}))
        tmp.replace(_in_flight_file())
    except OSError as e:
        log.warning("in-flight file: %s", e)


def _remove_cut_off_suites() -> None:
    """At the start, before any suite runs (suites.own_leftovers)."""
    if not _suites():
        return
    try:
        left = suites.own_leftovers(docker_gc.containers(docker_gc._run), PROJECT_ID)
        if left:
            ok = suites.remove([c.id for c in left])
            log.warning("leftovers of suite runs cut off by a restart %s: %s", "removed" if ok else "NOT removed",
                        ", ".join(c.name for c in left))
    except Exception as e:  # noqa: BLE001 — never stop the start over this
        log.warning("leftover suite containers not checked: %s", e)


_tick_errors: dict[str, str] = {}      # job -> its last error


def _guarded(name: str, fn, *args) -> None:
    """Run one periodic job of the poll loop; an error in it is logged (once,
    until it changes or goes away) and never ends the loop."""
    try:
        fn(*args)
        _tick_errors.pop(name, None)
    except Exception as e:  # noqa: BLE001
        if _tick_errors.get(name) != repr(e):
            _tick_errors[name] = repr(e)
            log.exception("%s tick failed", name)


async def poll_loop() -> None:
    """Main loop. Spawns refines, orchestrator runs and pipeline stages
    (implement stages gated per sub-repo) as background tasks."""
    log.info(
        "worker starting (cwd=%s, refine_model=%s [%s], execute_model=%s [%s], "
        "default_backend=%s, poll=%.1fs, max_refines=%d, max_executes=%d, base=%s, "
        "roles_dir=%s)",
        CWD,
        REFINE_MODEL or "<cli default>",
        _backend_for(REFINE_MODEL),
        EXECUTE_MODEL or "<cli default>",
        _backend_for(EXECUTE_MODEL),
        TASKS_AGENT_BACKEND,
        POLL_INTERVAL_S,
        MAX_PARALLEL_REFINES, MAX_PARALLEL_EXECUTES,
        os.environ.get("TASKS_API_URL", "(TASKS_API_URL unset)"),
        pipeline.roles_dir(),
    )
    log.info("user taps (Übernehmen, Jetzt laufen lassen) are taken from %s",
             triggers.describe(monitor_control.CONTROL_DIR))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    bg: set[asyncio.Task] = set()
    api_was_up = True
    pipeline_api_ok = True
    # The entrypoint just upgraded the CLIs; the first periodic refresh is
    # due CLI_REFRESH_H from now, not immediately.
    global _cli_refresh_last
    _cli_refresh_last = loop.time()
    monitor_control.write_env()
    for f in (_drain_file(), _in_flight_file()) if monitor_control.CONTROL_DIR else ():
        try:
            f.unlink(missing_ok=True)
        except OSError:
            pass
    suites.PROJECT = PROJECT_ID
    await asyncio.to_thread(_remove_cut_off_suites)
    was_draining = False
    while not stop.is_set():
        # Reap finished background tasks.
        for t in [t for t in bg if t.done()]:
            bg.discard(t)
            exc = t.exception()
            if exc is not None:
                log.error("background task crashed: %r", exc)

        drain = draining()
        if drain != was_draining:
            log.info("deploy waiting: starting nothing new, %d running" % len(bg) if drain
                     else "deploy wait lifted: back to normal")
            was_draining = drain
            if not drain:
                _guarded("in-flight file", lambda: _in_flight_file().unlink(missing_ok=True))
        if drain:
            _write_in_flight()
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_INTERVAL_S)
            except asyncio.TimeoutError:
                pass
            continue

        await _maybe_refresh_clis(loop.time())
        if api_was_up:
            try:
                await _auto_retry(loop.time())
            except Exception as e:  # noqa: BLE001 — never let this take the loop down
                log.warning("auto-retry check failed: %r", e)
        _guarded("monitor control", monitor_control.tick)
        if api_was_up:
            try:
                await asyncio.to_thread(_workspace_tick)
            except Exception:  # noqa: BLE001
                log.exception("workspace tick failed")
            _guarded("docker gc", _docker_gc_tick)
            _guarded("live suites", _live_suites_tick, bg)
        if TEAM.get("scouts") and api_was_up:
            _guarded("scouts", scouts.tick, TEAM, TEAM_DIR, monitor_control.CONTROL_DIR, PROJECT_LABEL, CWD,
                     os.environ.get("TASKS_API_URL", ""), bg, triggers.WORKER_DIR)

        try:
            refining = await asyncio.to_thread(tasks_api.list_tasks, "refining")
            if not api_was_up:
                log.info("tasks API reachable again")
                api_was_up = True
        except _API_ERRORS as e:
            if api_was_up:
                log.warning("tasks API unreachable: %s — will retry every %.1fs", e, POLL_INTERVAL_S)
                api_was_up = False
            refining = []

        # Pipeline statuses in their own try: a monitoring backend that
        # predates pipeline mode answers 400 for them, and that must not
        # take simple-mode refine down with it.
        planning: list[dict] = []
        running: list[dict] = []
        if api_was_up:
            try:
                planning = await asyncio.to_thread(tasks_api.list_tasks, "planning")
                running = await asyncio.to_thread(tasks_api.list_tasks, "running")
                if not pipeline_api_ok:
                    log.info("pipeline statuses reachable again")
                    pipeline_api_ok = True
            except _API_ERRORS as e:
                if pipeline_api_ok:
                    log.warning(
                        "pipeline statuses unavailable (%s) — backend without pipeline "
                        "mode? simple mode continues", e,
                    )
                    pipeline_api_ok = False

        # Tasks the user paused start nothing new (a running stage is not touched).
        refining = _not_user_paused(refining)
        planning = _not_user_paused(planning)
        running = _not_user_paused(running)

        # --- Pipeline: orchestrator runs (read-only, share the refine cap)
        plan_cands = [t for t in planning if t["id"] not in _in_flight_plans]
        plan_cands.sort(key=lambda t: (t["prio"], t["updated_at"]))
        for task in plan_cands:
            if _readonly_slots_used() >= MAX_PARALLEL_REFINES:
                break
            bg.add(_start_readonly(task, _in_flight_plans, _run_plan_slot))

        # --- Pipeline: the one running stage per task
        stage_cands = []
        for task in [t for t in running if t["id"] not in _in_flight_stage_tasks]:
            try:
                stages = await asyncio.to_thread(tasks_api.list_stages, task["id"])
            except _API_ERRORS as e:
                log.warning("[task %s] cannot list stages: %s", task["id"], e)
                continue
            stage = next((s for s in stages if s.get("status") == "running"), None)
            if stage is None:
                continue  # backend flipped it meanwhile; next poll re-checks
            stage_cands.append((task, stages, stage))
        stage_cands.sort(key=_stage_order)
        for task, stages, stage in stage_cands:
            isolated = stage.get("role") not in CONFIRM_ROLES and _uses_workspace(task, stages)
            if stage.get("role") in CONFIRM_ROLES and \
                    (other := _release_blocker(task["id"], _release_repos(task))) is not None:
                if (task["id"], int(stage["seq"])) not in _release_wait_noted:
                    bg.add(asyncio.create_task(_note_release_wait(task, stage, other)))
                continue  # a release on a shared repo is running
            if stage.get("kind") == pipeline.KIND_IMPLEMENT:
                if not _can_acquire_execute(task, isolated):
                    continue  # repo held by another execute/implement stage
            elif _readonly_slots_used() >= MAX_PARALLEL_REFINES:
                continue
            claimed = _claim_stage_slot(task, stage, isolated)
            bg.add(asyncio.create_task(_run_stage_slot(task, stage, isolated, claimed)))

        # --- Refines: global cap, no per-repo gating (read-only).
        # A task is pickup-eligible if either:
        #   * refined_spec is empty (a fresh refine just kicked off), OR
        #   * pending_reply is set (user queued a chat continuation —
        #     refined_spec stays populated as the running snapshot)
        refine_cands = [
            t for t in refining
            if t["id"] not in _in_flight_refines
            and (
                not (t.get("refined_spec") or "").strip()
                or (t.get("pending_reply") or "").strip()
            )
        ]
        refine_cands.sort(key=lambda t: (t["prio"], t["updated_at"]))
        for task in refine_cands:
            if _readonly_slots_used() >= MAX_PARALLEL_REFINES:
                break
            bg.add(_start_readonly(task, _in_flight_refines, _run_refine_slot))

        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_INTERVAL_S)
        except asyncio.TimeoutError:
            pass

    suites.STOPPING.set()
    log.info("worker stopping (%d background tasks in flight)", len(bg))
    if bg:
        # Give in-flight work a chance to finish so we don't leave half-
        # written specs / summaries behind. The Claude sessions will get
        # SIGTERM via the SDK's disconnect, so this usually returns
        # quickly.
        try:
            await asyncio.wait_for(asyncio.gather(*bg, return_exceptions=True), timeout=30)
        except asyncio.TimeoutError:
            log.warning("shutdown: gave up waiting for %d background tasks", len(bg))


# Exclusive flock so a second worker can't poll the same tasks DB. The kernel
# releases the lock automatically when this process exits (clean or crashed),
# so there is no stale-lock cleanup. Kept on /tmp so the host's tmpfs scrubs
# anything weird across reboots.
_LOCK_PATH = "/tmp/agent-team-worker.lock"
_lock_fh = None  # module-global so the FD stays open for the process lifetime


def _acquire_singleton_lock() -> None:
    """Acquire an exclusive flock on _LOCK_PATH or exit. Without this, two
    worker processes pollute the same tasks DB and both run Claude sessions
    for the same task — doubling tokens and racing the refine_complete /
    execute_complete callbacks (see git log for the 2026-05-28 incident)."""
    global _lock_fh
    _lock_fh = open(_LOCK_PATH, "w")
    try:
        fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        try:
            holder = Path(_LOCK_PATH).read_text().strip() or "<unknown>"
        except Exception:
            holder = "<unknown>"
        log.error(
            "another worker already holds %s (pid=%s) — exiting. "
            "If that PID is dead, remove the lock file and restart.",
            _LOCK_PATH, holder,
        )
        sys.exit(2)
    _lock_fh.truncate(0)
    _lock_fh.write(f"{os.getpid()}\n")
    _lock_fh.flush()


def main() -> None:
    _acquire_singleton_lock()
    asyncio.run(poll_loop())


if __name__ == "__main__":
    main()
