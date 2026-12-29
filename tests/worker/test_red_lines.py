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


def test_a_red_test_is_explained_before_it_is_changed():
    assert pipeline.RED_TEST_RULES in pipeline.test_rules("implement", ["app"])
    assert pipeline.RED_TEST_RULES not in pipeline.test_rules("advise", ["app"])
    failed = [{"seq": 1, "role": "x", "kind": "implement", "status": "done", "verdict": "fail"}]
    assert "asks for the cause first" in pipeline.build_plan_prompt({"id": 1, "title": "x"}, failed, [])


def test_the_planner_hears_what_needs_a_release():
    task = {"id": 1, "title": "x"}
    assert pipeline.RELEASE_NEEDED in pipeline.build_plan_prompt(task, [], [], frozenset({"release-manager"}))
    assert pipeline.RELEASE_NEEDED not in pipeline.build_plan_prompt(task, [], [])


def section(release=False, **task):
    return pipeline.red_lines_section(task, release)


def test_what_counts_as_permission():
    assert "task itself or the user's own answer" in section() and "{" not in section(release=True)
    own = section(self_started=1)
    assert "is no permission" in own and "task itself or" not in own
    seen = section(self_started=1, plan={"touches_ok": ["security", "unknown"]})
    assert "touches security and let it go on" in seen
    assert "click on this release" in section(release=True) and "click on this release" not in section()
