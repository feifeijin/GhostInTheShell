"""Scrum read models and the ScrumProvider port.

**The defining constraint of v0.2 (ADR-0011): ShellMate is never the system of record
for Scrum entities.** Sprints, Tasks, Subtasks, priority, ordering and acceptance
criteria belong to the external tracker. ShellMate reads them, orchestrates their
execution, and persists only *execution* records keyed by external identity.

Everything in this module is therefore a frozen value object fetched per orchestration
tick — never an entity, never migrated, never edited. If you find yourself wanting to
give one of these an `id` of ShellMate's own or write it to a table, the design has
gone wrong.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Protocol, runtime_checkable


class SprintState(str, Enum):
    """Sprint status as reported by the tracker. ShellMate never sets this."""

    FUTURE = "future"
    ACTIVE = "active"
    CLOSED = "closed"
    UNKNOWN = "unknown"


class TaskProviderState(str, Enum):
    """Work-item status in the tracker, normalized across providers."""

    NEW = "new"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    REMOVED = "removed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SprintRef:
    """A sprint as the tracker describes it."""

    id: str
    name: str
    goal: str = ""
    state: SprintState = SprintState.UNKNOWN
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SubtaskRef:
    """An ordered child of a Task. ``order`` is human-defined and authoritative —
    ShellMate never infers, reorders or derives dependencies from it."""

    id: str
    task_id: str
    order: int
    title: str
    description: str = ""
    state: TaskProviderState = TaskProviderState.UNKNOWN
    url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TaskRef:
    """A work item as the tracker describes it.

    ``priority`` follows the v0.1 convention: lower number dispatches first.
    """

    id: str
    sprint_id: str
    title: str
    description: str = ""
    acceptance_criteria: str = ""
    priority: int = 100
    state: TaskProviderState = TaskProviderState.UNKNOWN
    assignee: str = ""
    url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def is_executable(self) -> bool:
        """Whether ShellMate may pick this up at all.

        Deliberately permissive about *content* — an empty acceptance criteria is a
        planning smell the human owns, not something ShellMate should silently fix or
        refuse. Only tracker state excludes a task.
        """
        return self.state not in (TaskProviderState.DONE, TaskProviderState.REMOVED)


class ScrumProviderError(RuntimeError):
    """Provider failed. ``fatal`` means retrying cannot help (auth, config)."""

    def __init__(self, message: str, *, fatal: bool = False,
                 error_class: str = "scrum_provider_failed") -> None:
        super().__init__(message)
        self.fatal = fatal
        self.error_class = error_class


@runtime_checkable
class ScrumProvider(Protocol):
    """The seam onto an external system of record.

    Five reads and one narrowly-scoped optional write. Adding a create/update/delete
    method to this protocol would violate ADR-0011 — if a future need seems to require
    one, the answer is a human action, not a new verb.
    """

    name: str

    async def available(self) -> tuple[bool, str]:
        """(usable?, human explanation) — checked before a sprint is allowed to start."""
        ...

    async def get_active_sprint(self, project_ref: str) -> SprintRef | None:
        """The sprint currently in progress, or None."""
        ...

    async def list_tasks(self, sprint: SprintRef) -> list[TaskRef]:
        """Every task in the sprint, including done/removed — the orchestrator
        needs to see disappearance, not just presence (PLAN-v0.2 §6.2)."""
        ...

    async def list_subtasks(self, task: TaskRef) -> list[SubtaskRef]:
        """Ordered children. Empty list means the Task is executed as a single unit."""
        ...

    async def report_status(self, task: TaskRef, status: str, note: str = "",
                            links: dict[str, str] | None = None) -> None:
        """OPTIONAL, opt-in write-back of *execution facts only*.

        Permitted: "in progress", "PR opened: <url>", "blocked: awaiting decision".
        Forbidden: creating, renaming, reprioritising, decomposing or closing work.
        A provider that cannot write should make this a no-op rather than raise.
        """
        ...


def normalize_subtasks(subtasks: list[SubtaskRef]) -> list[SubtaskRef]:
    """Sort by human-defined order; ties broken by id for determinism.

    Providers return children in arbitrary order (ADO by revision, files by however
    they were typed). Execution order must be reproducible.
    """
    return sorted(subtasks, key=lambda s: (s.order, s.id))
