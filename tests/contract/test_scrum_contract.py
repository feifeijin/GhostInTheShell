"""The ScrumProvider port contract. Every provider must pass this suite.

Currently parametrized over FileScrumProvider; `AzureDevOpsScrumProvider` (Phase K)
must be added here before merge. The contract is deliberately about *behaviour under
imperfect input* — a hand-written YAML file and an enterprise work-item tracker are
both messy, and the orchestrator above must be able to trust the shape it gets back.
"""

from __future__ import annotations

import pytest

from shellmate.adapters.scrum.file import FileScrumProvider
from shellmate.core.scrum import (
    ScrumProvider,
    ScrumProviderError,
    SprintRef,
    SprintState,
    SubtaskRef,
    TaskProviderState,
    TaskRef,
    normalize_subtasks,
)

SPRINT_YAML = """
sprint:
  id: "2026-w31"
  name: "Sprint 31"
  goal: "Ship the tools page"
  state: active
tasks:
  - id: "T-2"
    title: "Second by priority"
    priority: 50
    state: ready
  - id: "T-1"
    title: "Add a Tools link"
    description: "Toolbar entry point"
    acceptance_criteria: "Link visible; routes to /tools"
    priority: 10
    state: ready
    subtasks:
      - id: "T-1.2"
        order: 2
        title: "Create the tools page"
      - id: "T-1.1"
        order: 1
        title: "Add the toolbar button"
  - id: "T-3"
    title: "Already finished"
    state: done
  - id: "T-4"
    title: "Pulled from the sprint"
    state: removed
"""


def write_sprint(tmp_path, text: str = SPRINT_YAML):
    d = tmp_path / ".shellmate"
    d.mkdir(parents=True, exist_ok=True)
    (d / "sprint.yaml").write_text(text)
    return tmp_path


@pytest.fixture(params=["file"])
def provider(request, tmp_path):
    if request.param == "file":
        write_sprint(tmp_path)
        return FileScrumProvider(str(tmp_path))
    raise AssertionError(f"unknown provider {request.param}")  # pragma: no cover


async def test_provider_satisfies_the_protocol(provider):
    assert isinstance(provider, ScrumProvider)
    assert provider.name


async def test_available_reports_usable(provider):
    ok, why = await provider.available()
    assert ok is True and why


async def test_active_sprint_carries_goal(provider):
    sprint = await provider.get_active_sprint("")
    assert sprint is not None
    assert sprint.id and sprint.goal
    assert sprint.state is SprintState.ACTIVE
    assert isinstance(sprint, SprintRef)


async def test_list_tasks_includes_done_and_removed(provider):
    """The orchestrator must be able to *see* disappearance, not just presence —
    a task that left the sprint mid-flight has to be detected (PLAN-v0.2 §6.2)."""
    sprint = await provider.get_active_sprint("")
    tasks = await provider.list_tasks(sprint)
    ids = {t.id for t in tasks}
    assert {"T-1", "T-2", "T-3", "T-4"} <= ids
    by_id = {t.id: t for t in tasks}
    assert by_id["T-3"].is_executable() is False    # done
    assert by_id["T-4"].is_executable() is False    # removed
    assert by_id["T-1"].is_executable() is True
    assert all(isinstance(t, TaskRef) for t in tasks)


async def test_task_fields_survive_the_round_trip(provider):
    sprint = await provider.get_active_sprint("")
    task = next(t for t in await provider.list_tasks(sprint) if t.id == "T-1")
    assert task.title == "Add a Tools link"
    assert task.acceptance_criteria.startswith("Link visible")
    assert task.priority == 10
    assert task.sprint_id == sprint.id


async def test_subtasks_come_back_orderable(provider):
    sprint = await provider.get_active_sprint("")
    task = next(t for t in await provider.list_tasks(sprint) if t.id == "T-1")
    subs = normalize_subtasks(await provider.list_subtasks(task))
    assert [s.id for s in subs] == ["T-1.1", "T-1.2"]     # declared out of order
    assert [s.order for s in subs] == [1, 2]
    assert all(isinstance(s, SubtaskRef) for s in subs)


async def test_task_without_subtasks_returns_empty_not_error(provider):
    """Empty means 'execute as one unit' — the implicit-single-subtask rule."""
    sprint = await provider.get_active_sprint("")
    task = next(t for t in await provider.list_tasks(sprint) if t.id == "T-2")
    assert await provider.list_subtasks(task) == []


async def test_report_status_never_raises(provider):
    """Opt-in write-back must degrade to a no-op, never break a run."""
    sprint = await provider.get_active_sprint("")
    task = (await provider.list_tasks(sprint))[0]
    await provider.report_status(task, "in_progress", "starting",
                                 {"pr": "https://example/pr/1"})


# ── file-provider specifics ─────────────────────────────────────────────────
async def test_missing_file_is_unavailable_with_an_actionable_message(tmp_path):
    ok, why = await FileScrumProvider(str(tmp_path)).available()
    assert ok is False and "sprint" in why.lower()


async def test_malformed_yaml_is_fatal_and_explains_itself(tmp_path):
    write_sprint(tmp_path, "sprint: [this is not a mapping\n")
    ok, why = await FileScrumProvider(str(tmp_path)).available()
    assert ok is False and why


async def test_file_without_sprint_key_is_rejected(tmp_path):
    write_sprint(tmp_path, "tasks:\n  - id: T-1\n")
    provider = FileScrumProvider(str(tmp_path))
    ok, _ = await provider.available()
    assert ok is False
    with pytest.raises(ScrumProviderError):
        await provider.get_active_sprint("")


async def test_unknown_state_word_degrades_rather_than_crashes(tmp_path):
    """A typo in a hand-written file should be visible, not fatal."""
    write_sprint(tmp_path, 'sprint:\n  id: s\n  state: activ\ntasks:\n'
                           '  - id: T\n    title: t\n    state: wibble\n')
    provider = FileScrumProvider(str(tmp_path))
    sprint = await provider.get_active_sprint("")
    assert sprint.state is SprintState.UNKNOWN
    task = (await provider.list_tasks(sprint))[0]
    assert task.state is TaskProviderState.UNKNOWN


async def test_closed_sprint_yields_no_active_sprint(tmp_path):
    write_sprint(tmp_path, 'sprint:\n  id: s\n  state: closed\ntasks: []\n')
    assert await FileScrumProvider(str(tmp_path)).get_active_sprint("") is None


async def test_file_provider_never_writes_the_humans_file(tmp_path):
    """ADR-0013: the human's file is the record; ShellMate only reads it."""
    write_sprint(tmp_path)
    path = tmp_path / ".shellmate" / "sprint.yaml"
    before = path.read_bytes()
    mtime = path.stat().st_mtime_ns

    provider = FileScrumProvider(str(tmp_path))
    sprint = await provider.get_active_sprint("")
    tasks = await provider.list_tasks(sprint)
    for t in tasks:
        await provider.list_subtasks(t)
        await provider.report_status(t, "done", "finished", {"pr": "http://x"})

    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == mtime
