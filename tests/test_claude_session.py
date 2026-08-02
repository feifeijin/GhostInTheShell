"""Regression tests for the Claude session's trailing-exception handling.

The SDK reports an error result twice: once as a ResultMessage on the stream, and
again as an exception when the CLI exits non-zero. If the exception overwrites the
first verdict, a quota pause silently becomes a hard failure — which would defeat
ShellMate's entire purpose. These tests lock that behaviour down.
"""

from __future__ import annotations

from shellmate.adapters.agents.claude_code import ClaudeCodeAdapter, ClaudeSession
from shellmate.core.events import AgentEventType
from shellmate.core.models import Project, Run, Task
from shellmate.core.ports import StartContext


class FakeResult:
    """Mimics claude_agent_sdk ResultMessage by class name."""

    def __init__(self, **kw):
        self.subtype = kw.get("subtype", "success")
        self.is_error = kw.get("is_error", False)
        self.result = kw.get("result")
        self.usage = kw.get("usage")
        self.total_cost_usd = kw.get("total_cost_usd")
        self.errors = kw.get("errors")
        self.api_error_status = kw.get("api_error_status")
        self.session_id = "sess-1"


ResultMessage = FakeResult
ResultMessage.__name__ = "ResultMessage"


def make_session(monkeypatch, messages, raise_after=None):
    """Build a ClaudeSession whose SDK query() yields `messages` then raises."""

    async def fake_query(prompt=None, options=None):
        for m in messages:
            yield m
        if raise_after is not None:
            raise raise_after

    import sys
    import types

    fake_sdk = types.ModuleType("claude_agent_sdk")
    fake_sdk.query = fake_query
    fake_sdk.ClaudeAgentOptions = lambda **kw: kw
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_sdk)

    project = Project(name="p", path="/tmp/p")
    task = Task(project_id=project.id, title="t", prompt="do it")
    run = Run(task_id=task.id, project_id=project.id, agent="claude-code")
    ctx = StartContext(run=run, task=task, project=project, workdir="/tmp/p",
                       instructions="do it")
    return ClaudeSession(ClaudeCodeAdapter(), ctx)


async def collect(session):
    return [ev async for ev in session.events()]


async def test_quota_verdict_survives_the_trailing_exception(monkeypatch):
    """THE regression: a 429 result followed by the SDK's exit-code exception."""
    session = make_session(
        monkeypatch,
        [ResultMessage(subtype="success", is_error=True, api_error_status=429)],
        raise_after=Exception("Claude Code returned an error result: success"))
    types_seen = [ev.type for ev in await collect(session)]
    assert AgentEventType.LIMIT_REACHED in types_seen
    assert AgentEventType.ERROR not in types_seen  # must NOT be downgraded to a failure


async def test_done_verdict_survives_the_trailing_exception(monkeypatch):
    session = make_session(
        monkeypatch,
        [ResultMessage(subtype="success", result="all good")],
        raise_after=Exception("Claude Code returned an error result: success"))
    types_seen = [ev.type for ev in await collect(session)]
    assert AgentEventType.DONE in types_seen
    assert AgentEventType.ERROR not in types_seen


async def test_exception_without_prior_verdict_is_still_reported(monkeypatch):
    """A genuine crash before any result must not be swallowed."""
    session = make_session(monkeypatch, [], raise_after=RuntimeError("cli vanished"))
    events = await collect(session)
    err = [e for e in events if e.type is AgentEventType.ERROR]
    assert err and err[0].data["error_class"] == "RuntimeError"


async def test_limit_worded_exception_without_result_is_classified(monkeypatch):
    session = make_session(monkeypatch, [],
                           raise_after=Exception("Claude usage limit reached"))
    types_seen = [ev.type for ev in await collect(session)]
    assert AgentEventType.LIMIT_REACHED in types_seen


async def test_stream_always_ends_with_session_ended(monkeypatch):
    session = make_session(monkeypatch, [ResultMessage(result="ok")],
                           raise_after=Exception("boom"))
    events = await collect(session)
    assert events[-1].type is AgentEventType.SESSION_ENDED
