"""File-based Scrum provider: the human's own file is the system of record.

For Solo Mode and for every automated test. The human writes `.shellmate/sprint.yaml`
in their project repo; ShellMate reads it and **never writes it** (ADR-0013). Because
the file is version-controlled and hand-edited, the constraint that ShellMate is not
the system of record holds even with no enterprise tracker present.

Format::

    sprint:
      id: "2026-w31"
      name: "Sprint 31"
      goal: "Ship the tools page"
      state: active            # future | active | closed
    tasks:
      - id: "T-1"
        title: "Add a Tools link to the toolbar"
        description: "..."
        acceptance_criteria: "Link visible; routes to /tools"
        priority: 10
        state: ready           # new | ready | in_progress | done | removed
        subtasks:
          - id: "T-1.1"
            order: 1
            title: "Add the toolbar button"
          - id: "T-1.2"
            order: 2
            title: "Create the tools page"

`report_status` is a deliberate no-op: writing back would mean editing the human's
file, which is exactly what this provider must not do.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from shellmate.core.scrum import (
    ScrumProviderError,
    SprintRef,
    SprintState,
    SubtaskRef,
    TaskProviderState,
    TaskRef,
)

log = logging.getLogger(__name__)

SPRINT_FILE = ".shellmate/sprint.yaml"


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _state(value: Any, enum_cls, default):
    """Tolerant enum coercion — a typo in a hand-written file should be visible,
    not fatal, so unknown values normalize to UNKNOWN rather than crashing a sprint."""
    if not value:
        return default
    try:
        return enum_cls(str(value).strip().lower().replace(" ", "_"))
    except ValueError:
        return enum_cls.UNKNOWN


class FileScrumProvider:
    name = "file"

    def __init__(self, project_path: str | None = None,
                 relative_path: str = SPRINT_FILE) -> None:
        """``project_path`` is optional so one instance can serve several projects.

        The daemon builds providers by name, before it knows which projects exist,
        and an enterprise tracker really is one instance for many repositories. The
        file provider is per-repo by nature, so it learns its path from the
        ``project_ref`` passed to ``get_active_sprint`` and remembers it for the
        follow-up reads in the same tick.
        """
        self.relative_path = relative_path
        self.project_path = Path(project_path) if project_path else None

    @property
    def path(self) -> Path:
        if self.project_path is None:
            raise ScrumProviderError(
                "no project selected — call get_active_sprint(project_path) first",
                fatal=True, error_class="scrum_unbound")
        return self.project_path / self.relative_path

    # -- availability ------------------------------------------------------
    async def available(self) -> tuple[bool, str]:
        if self.project_path is None:
            # Nothing to check yet; the per-project read reports its own problems,
            # with the path in the message, which is far more useful than a guess.
            return True, "file provider (path resolved per project)"
        if not self.path.exists():
            return False, (f"no sprint file at {self.path} — create it (see docs) or "
                           f"choose a different scrum provider")
        try:
            self._load()
        except ScrumProviderError as exc:
            return False, str(exc)
        return True, f"reading {self.path}"

    def _load(self) -> dict[str, Any]:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise ScrumProviderError("PyYAML is required for the file scrum provider",
                                     fatal=True, error_class="scrum_dependency") from exc
        try:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        except OSError as exc:
            raise ScrumProviderError(f"cannot read {self.path}: {exc}", fatal=True,
                                     error_class="scrum_unreadable") from exc
        except Exception as exc:  # noqa: BLE001 - yaml raises many shapes
            raise ScrumProviderError(f"{self.path} is not valid YAML: {exc}", fatal=True,
                                     error_class="scrum_malformed") from exc
        if not isinstance(raw, dict) or "sprint" not in raw:
            raise ScrumProviderError(
                f"{self.path} must contain a top-level 'sprint:' mapping", fatal=True,
                error_class="scrum_malformed")
        return raw

    # -- reads -------------------------------------------------------------
    async def get_active_sprint(self, project_ref: str) -> SprintRef | None:
        if project_ref:
            self.project_path = Path(project_ref)
        if not self.path.exists():
            # A project with no sprint file simply has no sprint. That is an ordinary
            # state — most repositories are not being run as sprints — not an error.
            return None
        data = self._load()
        s = data.get("sprint") or {}
        state = _state(s.get("state"), SprintState, SprintState.ACTIVE)
        if state is SprintState.CLOSED:
            return None
        sprint_id = str(s.get("id") or "sprint")
        return SprintRef(
            id=sprint_id, name=str(s.get("name") or sprint_id),
            goal=str(s.get("goal") or ""), state=state,
            starts_at=_parse_dt(s.get("starts_at")), ends_at=_parse_dt(s.get("ends_at")),
            url=str(s.get("url") or ""), raw=dict(s))

    async def list_tasks(self, sprint: SprintRef) -> list[TaskRef]:
        data = self._load()
        out: list[TaskRef] = []
        for i, t in enumerate(data.get("tasks") or []):
            if not isinstance(t, dict):
                continue
            task_id = str(t.get("id") or f"task-{i + 1}")
            out.append(TaskRef(
                id=task_id, sprint_id=sprint.id,
                title=str(t.get("title") or task_id),
                description=str(t.get("description") or ""),
                acceptance_criteria=str(t.get("acceptance_criteria") or ""),
                priority=int(t.get("priority", 100)),
                state=_state(t.get("state"), TaskProviderState, TaskProviderState.READY),
                assignee=str(t.get("assignee") or ""), url=str(t.get("url") or ""),
                raw=dict(t)))
        return out

    async def list_subtasks(self, task: TaskRef) -> list[SubtaskRef]:
        subs = (task.raw or {}).get("subtasks") or []
        out: list[SubtaskRef] = []
        for i, s in enumerate(subs):
            if not isinstance(s, dict):
                continue
            sub_id = str(s.get("id") or f"{task.id}.{i + 1}")
            out.append(SubtaskRef(
                id=sub_id, task_id=task.id,
                order=int(s.get("order", i + 1)),
                title=str(s.get("title") or sub_id),
                description=str(s.get("description") or ""),
                state=_state(s.get("state"), TaskProviderState, TaskProviderState.READY),
                url=str(s.get("url") or ""), raw=dict(s)))
        return out

    # -- write-back --------------------------------------------------------
    async def report_status(self, task: TaskRef, status: str, note: str = "",
                            links: dict[str, str] | None = None) -> None:
        """Deliberately a no-op: this provider's record is the human's own file, and
        ShellMate does not edit it. Progress is visible via `shellmate sprint status`
        and the event log instead."""
        log.debug("file provider: not writing status %r for task %s (by design)",
                  status, task.id)
