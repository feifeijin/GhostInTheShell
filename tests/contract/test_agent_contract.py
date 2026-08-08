"""The AgentAdapter port contract. Every adapter must pass this suite.

Currently parametrized over MockAgent; the Codex adapter (v0.5) and any
third-party adapter must be added here before merge.
"""

from __future__ import annotations

from typing import Any

import pytest

from shellmate.adapters.agents.mock import MockAgentAdapter
from shellmate.core.events import AgentEventType
from shellmate.core.models import Project, Run, Task
from shellmate.core.ports import AgentAdapter, AgentSession, StartContext


def make_ctx(tmp_path, adapter_name: str, scenario: list[dict[str, Any]] | None = None,
             resume_session_id: str | None = None,
             run: Run | None = None) -> StartContext:
    """Build a start context. Pass ``run`` to resume: a resumed session belongs to
    the *same* Run, which is what the supervisor does and what adapters assume."""
    project = Project(name="p", path=str(tmp_path))
    task = Task(project_id=project.id, title="t", prompt="do the thing")
    run = run or Run(task_id=task.id, project_id=project.id, agent=adapter_name)
    extra = {"scenario": scenario} if scenario else {}
    return StartContext(run=run, task=task, project=project, workdir=str(tmp_path),
                        instructions=task.prompt, resume_session_id=resume_session_id,
                        extra=extra)


@pytest.fixture(params=["mock"])
def adapter(request) -> AgentAdapter:
    return {"mock": MockAgentAdapter}[request.param]()


async def collect(session: AgentSession):
    return [ev async for ev in session.events()]


async def test_adapter_declares_identity_and_capabilities(adapter):
    assert isinstance(adapter, AgentAdapter)
    assert adapter.name and adapter.provider
    assert len(adapter.capabilities) > 0


async def test_stream_starts_and_ends_properly(adapter, tmp_path):
    session = await adapter.start(make_ctx(tmp_path, adapter.name))
    events = await collect(session)
    assert events[0].type is AgentEventType.SESSION_STARTED
    assert events[0].session_id
    assert events[-1].type is AgentEventType.SESSION_ENDED
    assert any(e.type is AgentEventType.DONE for e in events)


async def test_limit_ends_the_session(adapter, tmp_path):
    scenario = [{"output": "working"}, {"limit": {"reset_in": 0.1}}, {"output": "never seen"}]
    session = await adapter.start(make_ctx(tmp_path, adapter.name, scenario))
    events = await collect(session)
    types = [e.type for e in events]
    assert AgentEventType.LIMIT_REACHED in types
    assert types[-1] is AgentEventType.SESSION_ENDED
    assert not any(e.type is AgentEventType.DONE for e in events)
    limit = next(e for e in events if e.type is AgentEventType.LIMIT_REACHED)
    assert limit.data.get("provider")


async def test_resume_continues_not_repeats(adapter, tmp_path):
    scenario = [{"output": "part-1"}, {"limit": {"reset_in": 0.1}},
                {"output": "part-2"}, {"done": "finished"}]
    ctx = make_ctx(tmp_path, adapter.name, scenario)
    first = await adapter.start(ctx)
    first_events = await collect(first)
    assert any(e.type is AgentEventType.LIMIT_REACHED for e in first_events)

    ctx2 = make_ctx(tmp_path, adapter.name, scenario,
                    resume_session_id=first.session_id, run=ctx.run)
    second = await adapter.start(ctx2)
    second_events = await collect(second)
    outputs = [e.data["text"] for e in second_events if e.type is AgentEventType.OUTPUT]
    assert "part-2" in outputs
    assert "part-1" not in outputs  # no repetition of completed work
    assert any(e.type is AgentEventType.DONE for e in second_events)


async def test_stop_is_idempotent(adapter, tmp_path):
    session = await adapter.start(make_ctx(tmp_path, adapter.name))
    await session.stop()
    await session.stop()
    events = await collect(session)
    assert events[-1].type is AgentEventType.SESSION_ENDED


async def test_probe_answers(adapter):
    assert isinstance(await adapter.probe(), bool)
