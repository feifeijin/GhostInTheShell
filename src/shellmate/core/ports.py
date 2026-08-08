"""Ports: the Protocol seams every adapter implements.

Import direction is law — adapters import this module; the core never imports adapters.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from shellmate.core.events import AgentEvent, PlatformEvent
from shellmate.core.models import (
    Checkpoint,
    Project,
    QuotaObservation,
    Run,
    RunState,
    Task,
    TaskState,
)


class AgentCapability(str, Enum):
    STRUCTURED_EVENTS = "structured_events"
    NATIVE_RESUME = "native_resume"
    REPORTS_USAGE = "reports_usage"
    DETECTS_LIMIT = "detects_limit"
    INTERACTIVE_PTY = "interactive_pty"
    PERMISSION_HOOKS = "permission_hooks"
    QUOTA_PROBE = "quota_probe"


@dataclass
class StartContext:
    """Everything an adapter needs to start (or resume) a session for a run."""

    run: Run
    task: Task
    project: Project
    workdir: str
    instructions: str  # fully composed prompt (task prompt or ledger resume prompt)
    resume_session_id: str | None = None  # set -> native resume attempt
    extra: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class AgentSession(Protocol):
    """A live (or logically live) agent session owned by an adapter."""

    @property
    def session_id(self) -> str | None: ...

    def events(self) -> AsyncIterator[AgentEvent]:
        """Yield normalized events until the session ends. Must terminate."""
        ...

    async def send(self, text: str) -> None:
        """Deliver human input (answers, steering) into the session."""
        ...

    async def stop(self) -> None:
        """Terminate the session. Idempotent."""
        ...


@runtime_checkable
class AgentAdapter(Protocol):
    """One installed coding agent (Claude Code, Codex CLI, mock, ...)."""

    name: str  # registry key, e.g. "claude-code"
    provider: str  # quota-accounting key, e.g. "anthropic"
    capabilities: frozenset[AgentCapability]

    async def start(self, ctx: StartContext) -> AgentSession: ...

    async def probe(self) -> bool:
        """Cheap 'is quota available?' check. Adapters without QUOTA_PROBE return True."""
        ...


@dataclass
class Notification:
    text: str
    kind: str = "info"  # info | wait | resume | done | fail | question
    run_id: str | None = None
    task_id: str | None = None


@dataclass
class InboundCommand:
    verb: str  # status | tasks | pause | resume | cancel | answer | help
    args: list[str]
    raw: str
    channel: str
    sender: str  # channel-native identity, already allowlisted by the channel


@runtime_checkable
class Channel(Protocol):
    """A communication surface: renders notifications out, normalizes commands in."""

    name: str
    tier: str  # "text" | "markdown" | "interactive"

    async def start(self, on_command: Callable[[InboundCommand], Awaitable[str]]) -> None:
        """Begin serving. on_command returns the reply text to deliver to the sender."""
        ...

    async def stop(self) -> None: ...

    async def notify(self, note: Notification) -> None: ...


@dataclass
class ReviewComment:
    """An unresolved comment on a pull request, from a human or a bot."""

    id: str
    author: str
    body: str
    file: str = ""
    line: int | None = None
    is_bot: bool = False
    resolved: bool = False
    url: str = ""


@dataclass
class PrState:
    """Everything the Task coordinator needs to decide what happens next."""

    exists: bool = False
    url: str = ""
    state: str = "unknown"          # open | merged | closed | unknown
    mergeable: bool | None = None
    checks_total: int = 0
    checks_pending: int = 0
    checks_failing: list[str] = field(default_factory=list)
    approvals: int = 0
    changes_requested: bool = False
    detail: str = ""

    @property
    def ci_green(self) -> bool:
        return not self.checks_failing and self.checks_pending == 0

    @property
    def ci_red(self) -> bool:
        return bool(self.checks_failing)


@dataclass
class MergeResult:
    merged: bool
    detail: str = ""
    sha: str = ""


@dataclass
class PublishResult:
    """Outcome of pushing a branch and opening/updating its pull request."""

    branch: str
    pr_url: str | None = None
    created: bool = False  # False -> an existing PR was updated
    detail: str = ""


class PublishError(RuntimeError):
    """Publishing failed. ``fatal`` means retrying cannot help (auth, permission)."""

    def __init__(self, message: str, *, fatal: bool = False,
                 error_class: str = "publish_failed") -> None:
        super().__init__(message)
        self.fatal = fatal
        self.error_class = error_class


@runtime_checkable
class VcsProvider(Protocol):
    """A code-hosting platform: push branches, open pull requests, read checks.

    Implementations must hold NO credentials of their own — they use the
    operator's ambient git/CLI auth, so a compromised ShellMate leaks no new
    secret (ARCHITECTURE.md §15.1).
    """

    name: str

    async def available(self) -> tuple[bool, str]:
        """(usable?, human explanation) — checked before a run is allowed to publish."""
        ...

    async def push(self, repo_path: str, local_branch: str, remote_branch: str,
                   remote: str = "origin", force: bool = False) -> None: ...

    async def open_or_update_pr(self, repo_path: str, head: str, base: str | None,
                                title: str, body: str) -> PublishResult:
        """Idempotent: opens a PR, or updates the one already open for ``head``."""
        ...

    async def pr_status(self, repo_path: str, head: str) -> dict[str, Any]:
        """Raw CI/check state for the branch's PR (v0.1.5 shape, kept for callers)."""
        ...

    async def pr_state(self, repo_path: str, head: str) -> PrState:
        """Normalized PR state: checks, approvals, mergeability."""
        ...

    async def pr_reviews(self, repo_path: str, head: str) -> list[ReviewComment]:
        """Unresolved review comments. The input to the PR feedback loop — this is
        how a human's request reaches the agent."""
        ...

    async def merge(self, repo_path: str, head: str,
                    method: str = "squash") -> MergeResult:
        """Merge the PR. Opt-in, never the default, never in Team Mode."""
        ...


class StateStore(Protocol):
    """Single source of truth. One writer (the daemon); CLI does short transactions."""

    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def migrate(self) -> None: ...

    # projects
    async def upsert_project(self, project: Project) -> None: ...
    async def get_project(self, ref: str) -> Project | None:
        """Look up by id or by name."""
        ...
    async def list_projects(self) -> list[Project]: ...

    # tasks
    async def add_task(self, task: Task) -> None: ...
    async def get_task(self, task_id: str) -> Task | None: ...
    async def list_tasks(self, states: list[TaskState] | None = None) -> list[Task]: ...
    async def update_task(self, task: Task) -> None: ...
    async def next_pending_task(self) -> Task | None:
        """Highest-priority PENDING task (priority asc, created_at asc), or None."""
        ...

    # runs
    async def add_run(self, run: Run) -> None: ...
    async def get_run(self, run_id: str) -> Run | None: ...
    async def update_run(self, run: Run) -> None: ...
    async def list_runs(self, states: list[RunState] | None = None,
                        task_id: str | None = None) -> list[Run]: ...

    # events
    async def append_event(self, event: PlatformEvent) -> int: ...
    async def tail_events(self, n: int = 50, run_id: str | None = None) -> list[PlatformEvent]: ...

    # checkpoints
    async def add_checkpoint(self, checkpoint: Checkpoint) -> None: ...
    async def latest_checkpoint(self, run_id: str) -> Checkpoint | None: ...

    # quota
    async def add_quota_observation(self, obs: QuotaObservation) -> None: ...
    async def latest_quota_observation(self, provider: str) -> QuotaObservation | None: ...


class Clock(Protocol):
    """Injectable time source so schedulers are testable."""

    def now(self) -> datetime: ...

    async def sleep(self, seconds: float) -> None: ...
