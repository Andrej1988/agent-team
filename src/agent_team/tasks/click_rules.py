"""What a change really contains that only the user may let through
(docs/TASKS-V2.md, "Rote Linien").

``red_lines.py`` asks the lead and the planner. This looks at the diff, so it
also finds what nobody mentioned: addresses new to the code, in every project,
and what the project's own rules name. Those are in ``click-rules.yaml`` next
to projects.yaml, where agents cannot write, read anew each time:

    myproject:
      advisor: legal        # role that gives its opinion before the user decides
      rules:
        - {line: legal, what: Impressum, files: 'templates/imprint\\.html$'}
        - {line: source, what: neues Quellen-Modul, new_files: 'providers/[^/]+\\.py$'}
        - {line: source, what: häufigere Abrufe, files: 'sources\\.yml$', smaller: 'interval'}

``line`` is one of red_lines.TOUCHES. ``files`` / ``new_files`` match
"<repo>/<path>"; without them a rule sees all code, but no tests and no docs.
Of the patterns ``added``, ``removed`` (fewer such lines than before),
``changed`` (one line each) and ``smaller``, ``larger`` (a setting's name; a
limit that is gone counts too, and one that is new for ``larger``) one is
enough; without any, the change of the file is.

A project whose autopilot rolls out by itself needs its entry, if only
``{rules: []}``: a lost file or a typo must not pass for "nothing to ask".
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Iterable, NamedTuple, Optional

import yaml

from .. import projects
from . import hosts, red_lines

log = logging.getLogger("agent_team.click_rules")

UNREADABLE = "die Klick-Regeln des Projekts sind nicht lesbar"
_PATTERNS = ("files", "new_files", "added", "removed", "changed", "smaller", "larger")


class Hit(NamedTuple):
    line: str       # red_lines.TOUCHES
    what: str       # for the user
    path: str

    def __str__(self) -> str:
        return f"{self.what} ({self.path})"


@dataclass
class Change:
    """One file of the diff."""
    repo: str
    paths: tuple[str, ...]      # old and new name
    new: bool = False
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.paths[-1]


@dataclass(frozen=True)
class Rule:
    line: str
    what: str
    files: Optional[re.Pattern] = None
    new_files: Optional[re.Pattern] = None
    added: Optional[re.Pattern] = None
    removed: Optional[re.Pattern] = None
    changed: Optional[re.Pattern] = None
    smaller: Optional[re.Pattern] = None
    larger: Optional[re.Pattern] = None


@dataclass(frozen=True)
class Rules:
    rules: tuple[Rule, ...] = ()
    advisor: str = ""


def parse(cfg: object) -> Rules:
    """One project's block; raises ValueError."""
    if cfg is None:
        return Rules()
    if not isinstance(cfg, dict) or set(cfg) - {"advisor", "rules"} or not isinstance(cfg.get("rules") or [], list):
        raise ValueError("click rules know only advisor and a list of rules")
    out = []
    for r in cfg.get("rules") or []:
        if not isinstance(r, dict) or set(r) - {"line", "what", *_PATTERNS} or any(not isinstance(v, str) or not v for v in r.values()):
            raise ValueError(f"click rule not understood: {r!r}")
        if r.get("line") not in red_lines.TOUCHES or not r.get("what") or not set(r) & set(_PATTERNS):
            raise ValueError(f"a click rule needs line ({', '.join(red_lines.TOUCHES)}), what and a pattern: {r!r}")
        try:
            out.append(Rule(r["line"], r["what"], **{k: re.compile(r[k], re.I) for k in _PATTERNS if k in r}))
        except re.error as e:
            raise ValueError(f"click rule {r['what']!r}: {e}") from None
    return Rules(tuple(out), str(cfg.get("advisor") or ""))


def load() -> Rules:
    """The current project's rules; raises ValueError when they are there but not readable."""
    path = projects.CONFIG_FILE.with_name("click-rules.yaml")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        raw = {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise ValueError(str(e)) from e
    if not isinstance(raw, dict):
        raise ValueError("click-rules.yaml is a mapping of projects")
    project = projects.current()
    if raw.get(project.id) is None and project.autopilot_release:
        raise ValueError(f"no entry for {project.id} in click-rules.yaml, but its autopilot rolls out by itself")
    return parse(raw.get(project.id))


def advisor() -> str:
    """The role whose opinion the user gets before deciding, "" = none."""
    try:
        return load().advisor
    except ValueError:
        return ""


def read(diff: str) -> list[Change]:
    """The files of a stored diff (worker/workspace.diff)."""
    out: list[Change] = []
    repo, cur, head = ".", None, True
    for line in diff.splitlines():
        if line.startswith("##### "):
            repo, cur, head = line[6:].rsplit(" (", 1)[0], None, True
        elif line.startswith("diff --git "):
            m = re.fullmatch(r"diff --git a/(.+) b/(.+)", line)
            cur, head = Change(repo, m.groups() if m else (line[11:],)), True
            out.append(cur)
        elif cur is None:
            continue
        elif line.startswith("@@"):
            head = False
        elif head:
            cur.new = cur.new or line.startswith("new file mode ")
        elif line[:1] == "+":
            cur.added.append(line[1:])
        elif line[:1] == "-":
            cur.removed.append(line[1:])
    return out


def _numbers(rx: re.Pattern, lines: Iterable[str]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    setting = re.compile(rf"""\b(?P<name>\w*(?:{rx.pattern})\w*)["']?\s*(?::[^=\d]{{0,40}})?[:=]\s*"""
                         r"""\(?(?P<value>-?\d[\d_]*(?:\.\d+)?)""", re.I)
    for line in lines:
        for m in setting.finditer(line):
            out.setdefault(m["name"].lower(), []).append(float(m["value"].replace("_", "")))
    return out


def _moved_by(rx: re.Pattern, gone: list[str], come: list[str], up: bool) -> bool:
    """A limit went up (``up``) or down, or is gone; a new maximum counts as up."""
    old, new = _numbers(rx, gone), _numbers(rx, come)
    if up and set(new) - set(old):
        return True
    for name, before in old.items():
        after = new.get(name, [])
        if len(after) < len(before) or any((b > a) if up else (b < a) for a, b in zip(before, after)):
            return True
    return False


def _matches(rule: Rule, c: Change, gone: list[str], come: list[str]) -> bool:
    names = [f"{c.repo}/{p}" for p in c.paths]
    if rule.new_files and not (c.new and any(rule.new_files.search(n) for n in names)):
        return False
    if rule.files and not any(rule.files.search(n) for n in names):
        return False
    if not rule.files and not rule.new_files and not hosts.code(c.path):
        return False
    lines = (rule.added, rule.removed, rule.changed, rule.smaller, rule.larger)
    if not any(lines):
        return True
    return bool(rule.added and any(rule.added.search(x) for x in come)
                or rule.removed and sum(bool(rule.removed.search(x)) for x in gone) > sum(bool(rule.removed.search(x)) for x in come)
                or rule.changed and any(rule.changed.search(x) for x in (*come, *gone))
                or rule.smaller and _moved_by(rule.smaller, gone, come, up=False)
                or rule.larger and _moved_by(rule.larger, gone, come, up=True))


def _moved(changes: list[Change]) -> set[str]:
    """Longer lines that went from one place to another (a short one like
    "enabled: true" stands in many places)."""
    return {x for x in {" ".join(x.split()) for c in changes for x in c.added}
            & {" ".join(x.split()) for c in changes for x in c.removed} if len(x) >= 30}


def in_changes(changes: list[Change], rules: Iterable[Rule]) -> list[Hit]:
    """One hit per rule. A line that only moved is no change: within its repo,
    for ``legal`` within its file (a notice counts where it stands)."""
    out: dict[tuple[str, str], Hit] = {}
    in_repo = {repo: _moved([c for c in changes if c.repo == repo]) for repo in {c.repo for c in changes}}
    for c in changes:
        def left(lines: list[str], moved: set[str]) -> list[str]:
            rest = [x for x in lines if " ".join(x.split()) not in moved]
            return [hosts.without_comment(x) for x in rest] if hosts.code(c.path) else rest
        far, near = in_repo[c.repo], _moved([c])
        wide, strict = (left(c.removed, far), left(c.added, far)), (left(c.removed, near), left(c.added, near))
        for rule in rules:
            if (rule.line, rule.what) not in out and _matches(rule, c, *(strict if rule.line == "legal" else wide)):
                out[rule.line, rule.what] = Hit(rule.line, rule.what, c.path)
    return list(out.values())


def found(diff: str, state: dict) -> list[Hit]:
    """All hits of a task's change; raises ValueError when something is not readable.
    ``state``: what the worker wrote beside the diff (new_hosts per repo)."""
    out = in_changes(read(diff), load().rules)
    for name, repo in sorted((state.get("repos") or {}).items()):
        if not repo.get("ahead"):
            continue
        new = repo.get("new_hosts")
        if not isinstance(new, list):
            raise ValueError(f"new addresses in {name} not looked for")
        out += [Hit("source", f"neue Internet-Adresse {host}", path) for host, path in new]
    return out


def in_task(task_id: int) -> Optional[dict[str, list[str]]]:
    """For a task under way: what its branch contains by now, by line. None =
    not readable, what was known before still counts (and the release, which
    looks again, says no)."""
    try:
        base = projects.current().control_dir / "worktrees" / str(int(task_id))
        state = json.loads(base.with_suffix(".json").read_text(encoding="utf-8"))
        hits = found(base.with_suffix(".diff").read_text(encoding="utf-8"), state)
    except FileNotFoundError:
        return {}       # no branch (yet)
    except (OSError, ValueError, LookupError, RuntimeError, AttributeError, TypeError) as e:
        log.warning("task #%s: change not checked for click rules: %s", task_id, e)
        return None
    out: dict[str, list[str]] = {}
    for h in hits:
        out.setdefault(h.line, []).append(str(h))
    return out
