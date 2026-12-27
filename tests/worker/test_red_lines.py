"""Planner and stages are told the red lines (tasks/red_lines.py)."""

import re

from agent_team.tasks import red_lines
from agent_team.worker import lead, pipeline


def test_every_name_the_prompts_offer_is_known():
    for text in (lead.TOUCHES_NOTE, pipeline.PLAN_TOUCHES):
        assert set(re.findall(r'"([a-z_]+)": ?', text)) - {"touches"} <= set(red_lines.TOUCHES)
        assert all(f'"{t}"' in text for t in red_lines.HOLD)


def test_planner_is_asked():
    assert pipeline.PLAN_TOUCHES in pipeline.build_plan_prompt({"id": 1, "title": "x", "status": "planning"}, [], [])
