"""The canonical event schema — the most important API in ShellMate.

Two families:

- ``AgentEvent``: what agent adapters emit. Every adapter, regardless of vendor,
  must translate its agent's behavior into this taxonomy. Versioned, additive-only.
- ``PlatformEvent``: facts persisted to the append-only event log and fanned out
  on the in-process bus (state changes, checkpoints, notifications, ...).

Payload contracts for ``AgentEvent.data`` (documented, additive-only):

- session.started: {"resumable": bool}
- session.ended:   {"reason": str}
- output:          {"text": str, "stream": str}
- tool.use:        {"tool": str, "summary": str, "risk": str}
- usage:           {"tokens_in": int, "tokens_out": int, "cost_usd": float}
- limit.reached:   {"provider": str, "window": str, "reset_at": iso8601|None, "message": str}
- question:        {"prompt": str, "options": list[str]}
- permission.request: {"action": str, "risk": str}
- progress:        {"summary": str}
- done:            {"result": str}
- error:           {"error_class": str, "message": str}
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

SCHEMA_VERSION = 1


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AgentEventType(str, Enum):
    SESSION_STARTED = "session.started"
    SESSION_ENDED = "session.ended"
    OUTPUT = "output"
    TOOL_USE = "tool.use"
    USAGE = "usage"
    LIMIT_REACHED = "limit.reached"
    QUESTION = "question"
    PERMISSION_REQUEST = "permission.request"
    PROGRESS = "progress"
    DONE = "done"
    ERROR = "error"


class AgentEvent(BaseModel):
    """Envelope for everything an agent adapter reports upward."""

    schema_version: int = SCHEMA_VERSION
    type: AgentEventType
    ts: datetime = Field(default_factory=utcnow)
    agent: str = ""
    session_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)

    # -- constructors ------------------------------------------------------
    @classmethod
    def session_started(cls, agent: str, session_id: str, resumable: bool) -> AgentEvent:
        return cls(type=AgentEventType.SESSION_STARTED, agent=agent, session_id=session_id,
                   data={"resumable": resumable})

    @classmethod
    def session_ended(cls, agent: str, session_id: str | None, reason: str = "") -> AgentEvent:
        return cls(type=AgentEventType.SESSION_ENDED, agent=agent, session_id=session_id,
                   data={"reason": reason})

    @classmethod
    def output(cls, agent: str, session_id: str | None, text: str,
               stream: str = "assistant") -> AgentEvent:
        return cls(type=AgentEventType.OUTPUT, agent=agent, session_id=session_id,
                   data={"text": text, "stream": stream})

    @classmethod
    def tool_use(cls, agent: str, session_id: str | None, tool: str, summary: str = "",
                 risk: str = "normal") -> AgentEvent:
        return cls(type=AgentEventType.TOOL_USE, agent=agent, session_id=session_id,
                   data={"tool": tool, "summary": summary, "risk": risk})

    @classmethod
    def usage(cls, agent: str, session_id: str | None, tokens_in: int = 0,
              tokens_out: int = 0, cost_usd: float = 0.0) -> AgentEvent:
        return cls(type=AgentEventType.USAGE, agent=agent, session_id=session_id,
                   data={"tokens_in": tokens_in, "tokens_out": tokens_out, "cost_usd": cost_usd})

    @classmethod
    def limit_reached(cls, agent: str, session_id: str | None, provider: str,
                      window: str = "unknown", reset_at: datetime | None = None,
                      message: str = "") -> AgentEvent:
        return cls(type=AgentEventType.LIMIT_REACHED, agent=agent, session_id=session_id,
                   data={"provider": provider, "window": window,
                         "reset_at": reset_at.isoformat() if reset_at else None,
                         "message": message})

    @classmethod
    def question(cls, agent: str, session_id: str | None, prompt: str,
                 options: list[str] | None = None) -> AgentEvent:
        return cls(type=AgentEventType.QUESTION, agent=agent, session_id=session_id,
                   data={"prompt": prompt, "options": options or []})

    @classmethod
    def permission_request(cls, agent: str, session_id: str | None, action: str,
                           risk: str = "high") -> AgentEvent:
        return cls(type=AgentEventType.PERMISSION_REQUEST, agent=agent, session_id=session_id,
                   data={"action": action, "risk": risk})

    @classmethod
    def progress(cls, agent: str, session_id: str | None, summary: str) -> AgentEvent:
        return cls(type=AgentEventType.PROGRESS, agent=agent, session_id=session_id,
                   data={"summary": summary})

    @classmethod
    def done(cls, agent: str, session_id: str | None, result: str = "") -> AgentEvent:
        return cls(type=AgentEventType.DONE, agent=agent, session_id=session_id,
                   data={"result": result})

    @classmethod
    def error(cls, agent: str, session_id: str | None, error_class: str,
              message: str = "") -> AgentEvent:
        return cls(type=AgentEventType.ERROR, agent=agent, session_id=session_id,
                   data={"error_class": error_class, "message": message})

    def reset_at(self) -> datetime | None:
        """Parse reset_at from a limit.reached event, if present."""
        raw = self.data.get("reset_at")
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw)
        except (ValueError, TypeError):
            return None


class EventKind:
    """Kinds for the persisted platform event log (string constants, additive-only)."""

    TASK_CREATED = "task.created"
    TASK_STATE = "task.state_changed"
    RUN_CREATED = "run.created"
    RUN_STATE = "run.state_changed"
    CHECKPOINT_SAVED = "checkpoint.saved"
    QUOTA_OBSERVED = "quota.observed"
    NOTIFICATION_SENT = "notification.sent"
    COMMAND_RECEIVED = "command.received"
    GATE_RESULT = "gate.result"
    PUBLISHED = "run.published"
    PUBLISH_FAILED = "run.publish_failed"

    # -- v0.2 Scrum orchestration (additive only) --
    SPRINT_STARTED = "sprint.started"
    SPRINT_STATE = "sprint.state_changed"
    SPRINT_PROGRESS = "sprint.progress"
    SPRINT_CLOSED = "sprint.closed"
    TASK_DISCOVERED = "task.discovered"
    TASK_EXEC_STATE = "task.state_changed"
    TASK_DRIFT = "task.drift"            # the tracker changed the item under us
    REVIEW_STARTED = "review.started"
    REVIEW_COMPLETED = "review.completed"
    FINDING_RECORDED = "finding.recorded"
    PR_FEEDBACK = "pr.feedback"
    PR_MERGED = "pr.merged"
    # The Human Boundary. These two are what make the intervention rate
    # (PLAN-v0.2 §1.5) computable from the event log alone — never remove them
    # without providing another way to count interventions.
    HUMAN_INTERVENTION_REQUIRED = "human.intervention.required"
    HUMAN_INTERVENTION_RESOLVED = "human.intervention.resolved"
    DAEMON = "daemon"
    AGENT_PREFIX = "agent."  # agent.* passthrough, e.g. "agent.output"


class PlatformEvent(BaseModel):
    """A fact appended to the event log and published on the bus."""

    schema_version: int = SCHEMA_VERSION
    id: int | None = None  # assigned by the store on append
    ts: datetime = Field(default_factory=utcnow)
    kind: str
    project_id: str | None = None
    task_id: str | None = None
    run_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_agent_event(cls, ev: AgentEvent, run_id: str, task_id: str | None = None,
                         project_id: str | None = None) -> PlatformEvent:
        return cls(kind=EventKind.AGENT_PREFIX + ev.type.value, run_id=run_id, task_id=task_id,
                   project_id=project_id, ts=ev.ts,
                   data={"agent": ev.agent, "session_id": ev.session_id, **ev.data})
