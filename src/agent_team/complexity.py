"""Task complexity -> model per role, to save usage on simple tasks.

Every task can carry a complexity (low / medium / high). The lead, the
refine run or the planner estimates it; the user can change it on the
proposal card or in the task. Every role has a weight class (``tier:`` in
its front matter: heavy / normal / light). The stage model then comes from

    complexity x tier -> model alias

instead of the role's fixed ``default_model``. A stage that already failed
once (or a task with two failed verdicts) runs one complexity level higher,
so starting cheap does not mean failing.

Pure functions, no I/O: used by the web app (labels, validation) and the
worker (model choice).
"""

from __future__ import annotations

from typing import Iterable, Optional

LEVELS = ("low", "medium", "high")
LABEL = {"low": "niedrig", "medium": "mittel", "high": "hoch"}
TIERS = ("heavy", "normal", "light")
TIER_LABEL = {"heavy": "schwer", "normal": "normal", "light": "leicht"}

# complexity -> tier -> Claude model alias
MATRIX: dict[str, dict[str, str]] = {
    "high": {"heavy": "opus", "normal": "opus", "light": "sonnet"},
    "medium": {"heavy": "opus", "normal": "sonnet", "light": "sonnet"},
    "low": {"heavy": "sonnet", "normal": "sonnet", "light": "haiku"},
}

_ALIASES = {"low": "low", "niedrig": "low", "gering": "low", "einfach": "low",
            "medium": "medium", "mittel": "medium", "mid": "medium",
            "high": "high", "hoch": "high", "komplex": "high"}


def normalize(value: Optional[str]) -> Optional[str]:
    """'mittel' / 'Medium' / ' hoch ' -> level id; unknown/empty -> None."""
    return _ALIASES.get((value or "").strip().lower())


def tier_of(tier: Optional[str], default_model: Optional[str]) -> str:
    """The role's weight class: explicit ``tier:`` wins; otherwise derived
    from its fixed model (opus/fable -> heavy, haiku -> light, else normal)."""
    t = (tier or "").strip().lower()
    t = {"schwer": "heavy", "leicht": "light"}.get(t, t)
    if t in TIERS:
        return t
    m = (default_model or "").strip().lower()
    if "opus" in m or "fable" in m:
        return "heavy"
    if "haiku" in m:
        return "light"
    return "normal"


def escalated(level: str, steps: int) -> str:
    i = min(len(LEVELS) - 1, LEVELS.index(level) + max(0, steps))
    return LEVELS[i]


def escalation(stage: dict, stages: Iterable[dict]) -> int:
    """One level up when this stage is re-run after a 'fail' verdict, an
    earlier stage of the same role failed, or two stages of the task ended
    with 'fail' (e.g. the reviewer rejected twice). Re-runs after a crash or
    the usage limit do not count: the model was not the problem."""
    role = stage.get("role")
    seq = stage.get("seq")
    if stage.get("verdict") == "fail":
        return 1
    fails = 0
    for s in stages:
        if s.get("seq") == seq:
            continue
        bad = s.get("verdict") == "fail"
        if bad and s.get("role") == role:
            return 1
        fails += bad
    return 1 if fails >= 2 else 0


def stage_model(task: dict, stage: dict, stages: Iterable[dict],
                tier: Optional[str], default_model: Optional[str]) -> Optional[str]:
    """Model alias for a stage from the task's complexity, or None when the
    task has none (then the role default applies as before)."""
    level = normalize(task.get("complexity"))
    if level is None:
        return None
    level = escalated(level, escalation(stage, stages))
    return MATRIX[level][tier_of(tier, default_model)]


def models_line(level: Optional[str]) -> str:
    """'Opus/Sonnet/Haiku' for schwer/normal/leicht — shown next to the level."""
    lv = normalize(level)
    if lv is None:
        return ""
    return " / ".join(f"{TIER_LABEL[t]} {MATRIX[lv][t].capitalize()}" for t in TIERS)
