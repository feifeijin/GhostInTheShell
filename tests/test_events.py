from __future__ import annotations

from datetime import datetime, timedelta, timezone

from shellmate.core.events import (
    SCHEMA_VERSION,
    AgentEvent,
    AgentEventType,
    EventKind,
    PlatformEvent,
    utcnow,
)


def test_constructors_fill_documented_payloads():
    reset = utcnow() + timedelta(hours=5)
    ev = AgentEvent.limit_reached("mock", "s1", provider="anthropic", window="5h",
                                  reset_at=reset, message="limit hit")
    assert ev.type is AgentEventType.LIMIT_REACHED
    assert ev.schema_version == SCHEMA_VERSION
    assert ev.data["provider"] == "anthropic"
    assert ev.reset_at() == reset

    q = AgentEvent.question("mock", "s1", "Which DB?", options=["sqlite", "postgres"])
    assert q.data["options"] == ["sqlite", "postgres"]

    u = AgentEvent.usage("mock", "s1", tokens_in=10, tokens_out=20, cost_usd=0.05)
    assert u.data["cost_usd"] == 0.05


def test_agent_event_json_round_trip():
    ev = AgentEvent.output("claude-code", "sess", "hello", stream="assistant")
    raw = ev.model_dump_json()
    back = AgentEvent.model_validate_json(raw)
    assert back == ev


def test_reset_at_absent_or_garbage_is_none():
    ev = AgentEvent.limit_reached("mock", None, provider="anthropic")
    assert ev.reset_at() is None
    ev.data["reset_at"] = "not-a-date"
    assert ev.reset_at() is None


def test_platform_event_from_agent_event():
    ev = AgentEvent.done("mock", "s1", result="ok")
    pe = PlatformEvent.from_agent_event(ev, run_id="run_1", task_id="task_1", project_id="proj_1")
    assert pe.kind == "agent.done"
    assert pe.run_id == "run_1"
    assert pe.data["result"] == "ok"
    assert pe.data["agent"] == "mock"
    back = PlatformEvent.model_validate_json(pe.model_dump_json())
    assert back.kind == pe.kind and back.data == pe.data


def test_event_kinds_are_stable_strings():
    assert EventKind.RUN_STATE == "run.state_changed"
    assert EventKind.CHECKPOINT_SAVED == "checkpoint.saved"


def test_utcnow_is_aware():
    assert utcnow().tzinfo is timezone.utc
    assert isinstance(utcnow(), datetime)
