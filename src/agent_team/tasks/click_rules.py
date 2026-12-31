"""What a change really contains that only the user may let through
(docs/TASKS-V2.md, "Rote Linien").

``red_lines.py`` asks the lead and the planner. This looks at the diff, so it
also finds what nobody mentioned: addresses new to the code, in every project,
and what the project's own rules name. Those are in ``click-rules.yaml`` next
to projects.yaml, where agents cannot write, read anew each time:

    myproject:
      advisor: legal        # role that gives its opinion before the user decides
      checker: security     # role that may confirm what the app deletes (line "erase")
      rules:
        - {line: legal, what: Impressum, files: 'templates/imprint\\.html$'}
        - {line: source, what: neues Quellen-Modul, new_files: 'providers/[^/]+\\.py$'}
        - {line: source, what: häufigere Abrufe, files: 'sources\\.yml$', smaller: 'interval'}

``line`` is one of red_lines.TOUCHES. ``files`` / ``new_files`` match
"<repo>/<path>"; without them a rule sees all code, but no tests and no docs.
Of the patterns ``added``, ``removed`` (fewer such lines than before),
``changed`` (one line each) and ``smaller``, ``larger`` (a setting's name; a
limit that is gone counts too, and one that is new for ``larger``) one is
enough; without any, the change of the file is. ``wording: true`` (only with
``legal``) marks a text that may change without the user as long as the
adviser confirms that it is the wording alone, or a change that only helps the
users (``wording``).

A project whose autopilot rolls out by itself needs its entry, if only
``{rules: []}``: a lost file or a typo must not pass for "nothing to ask".
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Iterable, NamedTuple, Optional

import yaml

from .. import projects
from . import hosts, red_lines

log = logging.getLogger("agent_team.click_rules")

CUT = "…(gekürzt)…"    # workspace.diff ends so when it left something out
UNREADABLE = "die Klick-Regeln des Projekts sind nicht lesbar"
_PATTERNS = ("files", "new_files", "added", "removed", "changed", "smaller", "larger")
PLANNED = "plan"    # ``wording`` and ``change`` of a task that has changed nothing yet
LESS = "less:"      # before ``wording``: also says something else, which can only help the users
# What a legal text states as fact: numbers, addresses, links. Not the date it was revised, nor a task's number.
_FACT = re.compile(r"[^\s<>\"'()|*]*(?:\d|@|://)[^\s<>\"'()|*]*")
_NORM = re.compile(r"(\b(Art(ikel|icle)?|Abs(atz)?|Satz|lit|Nr|Ziff(er)?|ErwG|Recital)\b\.?|§+)\s*\d+[a-z]?\b", re.I)
# How long something is kept. Shorter is better for the users, so an adviser can say so.
_HOURS = {"stunde": 1, "hour": 1, "tag": 24, "day": 24, "woche": 168, "week": 168, "monat": 730, "month": 730, "jahr": 8760, "year": 8760}
_TERM = re.compile(rf"\b(\d+)(?:&nbsp;|[\s-])*({'|'.join(_HOURS)})(?:e?[ns]?)\b", re.I)
_LAYOUT = re.compile(r"""\b(class|id|style)=("[^"]*"|'[^']*')|</?h\d\b""", re.I)
_REVISED = re.compile(r"\b(Stand|Fassung|as of|last updated)\b\W{0,12}(vom )?(\d{1,2}\.\s?(\w+|\d{1,2}\.)\s?\d{4}|\w+ \d{1,2}, \d{4}|\d{4}-\d\d-\d\d)|#\d+", re.I)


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
    wording: bool = False


@dataclass(frozen=True)
class Rules:
    rules: tuple[Rule, ...] = ()
    advisor: str = ""
    checker: str = ""


def parse(cfg: object) -> Rules:
    """One project's block; raises ValueError."""
    if cfg is None:
        return Rules()
    if not isinstance(cfg, dict) or set(cfg) - {"advisor", "checker", "rules"} or not isinstance(cfg.get("rules") or [], list):
        raise ValueError("click rules know only advisor, checker and a list of rules")
    out = []
    for r in cfg.get("rules") or []:
        texts = {k: v for k, v in r.items() if k != "wording"} if isinstance(r, dict) else {}
        if set(texts) - {"line", "what", *_PATTERNS} or not texts or any(not isinstance(v, str) or not v for v in texts.values()):
            raise ValueError(f"click rule not understood: {r!r}")
        if r.get("wording", False) not in (True, False) or r.get("wording") and r.get("line") != "legal":
            raise ValueError(f"wording: true goes only with line: legal: {r!r}")
        if r.get("line") not in red_lines.TOUCHES or not r.get("what") or not set(r) & set(_PATTERNS):
            raise ValueError(f"a click rule needs line ({', '.join(red_lines.TOUCHES)}), what and a pattern: {r!r}")
        try:
            out.append(Rule(r["line"], r["what"], wording=bool(r.get("wording")), **{k: re.compile(r[k], re.I) for k in _PATTERNS if k in r}))
        except re.error as e:
            raise ValueError(f"click rule {r['what']!r}: {e}") from None
    return Rules(tuple(out), str(cfg.get("advisor") or ""), str(cfg.get("checker") or ""))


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


def checker() -> str:
    """The role that may confirm a change to what the app deletes, "" = none."""
    try:
        return load().checker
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


def _facts(lines: list[str], rule: Rule) -> tuple[Counter, Counter]:
    """What ``lines`` state, and the periods among it (in hours); of a rule that
    names lines, only in those."""
    rx = [r for r in (rule.added, rule.removed, rule.changed) if r]
    rest, terms = Counter(), Counter()
    for x in lines:
        if rx and not any(r.search(x) for r in rx):
            continue
        for strip in (_LAYOUT, _REVISED, _NORM):
            x = strip.sub(" ", x)
        terms.update(int(n) * _HOURS[unit.lower()] for n, unit in _TERM.findall(x))
        rest.update(t for m in _FACT.findall(_TERM.sub(" ", x)) if (t := m.strip(".,;:!?")))
    return rest, terms


def _says(c: Change, rule: Rule) -> Optional[str]:
    """"" = the text states the same facts as before, LESS = periods in it are
    new or shorter, None = something else is different: a longer period or one
    that is no longer named, an amount, an address, a link."""
    (old, before), (new, after) = _facts(c.removed, rule), _facts(c.added, rule)
    if old != new:
        return None
    gone, come = (sorted((a - b).elements(), reverse=True) for a, b in ((before, after), (after, before)))
    if len(come) < len(gone) or any(b > a for a, b in zip(gone, come)):
        return None
    return LESS if come else ""


def legal_texts(diff: str) -> set[str]:
    """Paths of the changed legal texts whose wording an adviser may let through."""
    rules = [r for r in load().rules if r.wording]
    return {p for c in read(diff) if in_changes([c], rules) for p in c.paths}


def _print(diff: str) -> str:
    """One name for exactly this change: what it adds and takes away outside
    tests. The same after the live branch moved on underneath it."""
    parts = []
    for repo in re.split(r"^(?=##### )", diff, flags=re.M):
        name = repo.partition("\n")[0].rsplit(" (", 1)[0]
        for part in re.split(r"^(?=diff --git )", repo, flags=re.M)[1:]:
            lines = part.splitlines()
            m = re.fullmatch(r"diff --git a/(.+) b/(.+)", lines[0])
            if m and all(hosts.TEST.search(p) for p in m.groups()):
                continue
            at = next((i for i, x in enumerate(lines) if x.startswith("@@")), None)     # None: a picture, say
            head = [x for x in lines[:at] if at is None or not x.startswith("index ")]
            body = [] if at is None else [x for x in lines[at:] if x[:1] in ("+", "-")]
            parts.append("\n".join([name, *head, *body]))
    return hashlib.sha256("\0".join(sorted(parts)).encode()).hexdigest()


def wording(diff: str) -> str:
    """What the adviser confirms with ``wording_only`` or ``in_users_favour``:
    this very change, or PLANNED while there is none. With LESS before it only
    the second is possible. "" = nobody can confirm it, the user decides: no
    marked legal text in it, another legal rule hit as well, or a number, an
    address or a link in a legal text is different (amounts, who is responsible,
    a longer period). Raises ValueError when something is not readable."""
    changes, rules = read(diff), [r for r in load().rules if r.line == "legal"]
    if not changes:
        return PLANNED
    texts = [(c, r) for c in changes for r in rules if r.wording and in_changes([c], [r])]
    if not texts or in_changes(changes, [r for r in rules if not r.wording]):
        return ""
    says = {_says(c, r) for c, r in texts}
    return "" if None in says else max(says) + _print(diff)


def change(diff: str) -> str:
    """What the checker confirms with ``deletes_right``: this very change, or PLANNED."""
    return _print(diff) if read(diff) else PLANNED


def _of_task(task_id: int, name: Callable[[str], str]) -> str:
    try:
        base = projects.current().control_dir / "worktrees" / str(int(task_id))
        diff = base.with_suffix(".diff").read_text(encoding="utf-8")
        return "" if CUT in diff[-100:] else name(diff)
    except FileNotFoundError:
        return PLANNED
    except (OSError, ValueError, LookupError, RuntimeError) as e:
        log.warning("task #%s: %s not checked: %s", task_id, name.__name__, e)
        return ""


def wording_in_task(task_id: int) -> str:
    """``wording`` of the task's branch as it is now; "" also when it is not readable."""
    return _of_task(task_id, wording)


def change_in_task(task_id: int) -> str:
    """``change`` of the task's branch as it is now; "" when it is not readable."""
    return _of_task(task_id, change)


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
