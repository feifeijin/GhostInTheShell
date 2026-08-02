"""Domain models. Pure data — no I/O."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from uuid import uuid4

from pydantic import BaseModel, Field

from shellmate.core.events import utcnow


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:10]}"


class RunState(str, Enum):
    QUEUED = "QUEUED"
    PREPARING = "PREPARING"
    RUNNING = "RUNNING"
    WAITING_QUOTA = "WAITING_QUOTA"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    WAITING_INPUT = "WAITING_INPUT"
    PAUSED = "PAUSED"
    RESUMING = "RESUMING"
    FINALIZING = "FINALIZING"
    PUBLISHING = "PUBLISHING"
    ADOPTING = "ADOPTING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class DesiredState(str, Enum):
    """What the human/API wants. Supervisors reconcile toward this."""

    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    CANCELLED = "CANCELLED"


class TaskState(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class Usage(BaseModel):
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0

    def add(self, tokens_in: int = 0, tokens_out: int = 0, cost_usd: float = 0.0) -> None:
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        self.cost_usd += cost_usd


class Budget(BaseModel):
    max_cost_usd: float | None = None
    max_tokens: int | None = None
    max_wall_seconds: int | None = None
    max_attempts: int = 2
    max_gate_retries: int = 2
    max_publish_attempts: int = 3  # transient network failures only; fatals don't retry

    def exceeded_by(self, usage: Usage) -> str | None:
        if self.max_cost_usd is not None and usage.cost_usd > self.max_cost_usd:
            return f"cost {usage.cost_usd:.2f} USD > budget {self.max_cost_usd:.2f} USD"
        if self.max_tokens is not None and (usage.tokens_in + usage.tokens_out) > self.max_tokens:
            return f"tokens {usage.tokens_in + usage.tokens_out} > budget {self.max_tokens}"
        return None


class Project(BaseModel):
    id: str = Field(default_factory=lambda: new_id("proj"))
    name: str
    path: str
    default_agent: str = "claude-code"
    gates: list[str] = Field(default_factory=list)  # shell commands run in worktree at FINALIZING
    # Publishing is opt-in per project: without it ShellMate never touches a remote.
    publish: bool = False
    remote: str = "origin"
    base_branch: str | None = None  # None -> the repo's current default branch
    created_at: datetime = Field(default_factory=utcnow)


class Task(BaseModel):
    id: str = Field(default_factory=lambda: new_id("task"))
    project_id: str
    title: str
    prompt: str
    agent: str | None = None  # None -> project default
    priority: int = 100  # lower dispatches first
    state: TaskState = TaskState.PENDING
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Run(BaseModel):
    id: str = Field(default_factory=lambda: new_id("run"))
    task_id: str
    project_id: str
    agent: str
    state: RunState = RunState.QUEUED
    desired_state: DesiredState = DesiredState.ACTIVE
    attempt: int = 1
    session_id: str | None = None
    session_resumable: bool = False
    worktree_path: str | None = None
    branch: str | None = None
    resume_at: datetime | None = None
    pending_question: str | None = None
    answer: str | None = None
    published_branch: str | None = None  # human-readable slug pushed to the remote
    pr_url: str | None = None
    publish_attempts: int = 0
    usage: Usage = Field(default_factory=Usage)
    budget: Budget = Field(default_factory=Budget)
    gate_retries: int = 0
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Checkpoint(BaseModel):
    id: str = Field(default_factory=lambda: new_id("ckpt"))
    run_id: str
    ts: datetime = Field(default_factory=utcnow)
    git_ref: str | None = None
    session_id: str | None = None
    ledger: str = ""
    reason: str = ""


class QuotaObservation(BaseModel):
    id: str = Field(default_factory=lambda: new_id("quota"))
    provider: str
    observed_at: datetime = Field(default_factory=utcnow)
    reset_at: datetime | None = None
    window: str = "unknown"
    note: str = ""
