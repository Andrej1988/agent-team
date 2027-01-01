"""Worker tests (their team: ``WORKER_TEAM_DIR`` in ``tests/conftest.py``)."""

import pytest


@pytest.fixture(autouse=True)
def not_shutting_down():
    """A test that shuts the worker down must not leave the next one in the
    same process waiting for a suite's turn forever."""
    yield
    from agent_team.worker import suites
    suites.STOPPING.clear()
