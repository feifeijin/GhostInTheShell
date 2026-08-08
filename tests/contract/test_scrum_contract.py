"""The ScrumProvider port contract. Every provider must pass this suite.

Currently parametrized over FileScrumProvider; `AzureDevOpsScrumProvider` (Phase K)
must be added here before merge. The contract is deliberately about *behaviour under
imperfect input* — a hand-written YAML file and an enterprise work-item tracker are
both messy, and the orchestrator above must be able to trust the shape it gets back.
"""

from __future__ import annotations

from dataclasses import dataclass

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


@dataclass
class Case:
    """A provider plus which of *its* work items plays each role in the contract.

    The suite was originally written against the file provider's fixture and asserted
    its literal ids. That made it a test of one adapter wearing a contract's clothes.
    A second provider cannot invent ids like "T-1" — Azure DevOps ids are integers it
    assigns — so the contract now names roles and each provider says which of its
    items fills them.
    """

    provider: object
    multi_subtask: str      # a task with several out-of-order children
    plain: str              # a task with no children at all
    done: str               # a task the tracker considers finished
    removed: str            # a task pulled from the sprint
    title: str              # the expected title of `multi_subtask`
    criteria_prefix: str
    priority: int
    subtask_ids: list       # children of `multi_subtask`, in the human's order


def _file_case(tmp_path) -> Case:
    write_sprint(tmp_path)
    return Case(provider=FileScrumProvider(str(tmp_path)),
                multi_subtask="T-1", plain="T-2", done="T-3", removed="T-4",
                title="Add a Tools link", criteria_prefix="Link visible",
                priority=10, subtask_ids=["T-1.1", "T-1.2"])


def _ado_case(_tmp_path) -> Case:
    from tests.test_azure_devops import Recorded
    return Case(provider=Recorded(),
                multi_subtask="1001", plain="1004", done="1003", removed="1005",
                title="Add a Tools link to the toolbar",
                criteria_prefix="- Link visible", priority=1,
                subtask_ids=["1003", "1002"])


CASES = {"file": _file_case, "azure_devops": _ado_case}


@pytest.fixture(params=list(CASES))
def case(request, tmp_path) -> Case:
    return CASES[request.param](tmp_path)


@pytest.fixture
def provider(case):
    return case.provider


async def test_provider_satisfies_the_protocol(provider):
    assert isinstance(provider, ScrumProvider)
    assert provider.name


async def test_available_reports_usable(provider):
    ok, why = await provider.available()
    assert ok is True and why


async def test_the_active_sprint_is_identifiable(provider):
    """Note what is *not* required: a goal.

    The first draft of this contract asserted `sprint.goal`. Azure DevOps iterations
    have no goal field, and inventing one would have meant an adapter fabricating
    intent. The Task's own acceptance criteria carry that. A contract that demands a
    field only one tracker has is a contract written for one tracker.
    """
    sprint = await provider.get_active_sprint("")
    assert sprint is not None
    assert isinstance(sprint, SprintRef)
    assert sprint.id and sprint.name
    assert sprint.state is SprintState.ACTIVE
    assert isinstance(sprint.goal, str)


async def test_list_tasks_includes_done_and_removed(case):
    """The orchestrator must be able to *see* disappearance, not just presence —
    a task that left the sprint mid-flight has to be detected (PLAN-v0.2 §6.2)."""
    provider = case.provider
    sprint = await provider.get_active_sprint("")
    tasks = await provider.list_tasks(sprint)
    by_id = {t.id: t for t in tasks}
    assert {case.multi_subtask, case.plain, case.removed} <= set(by_id)
    assert by_id[case.removed].is_executable() is False
    assert by_id[case.multi_subtask].is_executable() is True
    assert all(isinstance(t, TaskRef) for t in tasks)


async def test_task_fields_survive_the_round_trip(case):
    provider = case.provider
    sprint = await provider.get_active_sprint("")
    task = next(t for t in await provider.list_tasks(sprint)
                if t.id == case.multi_subtask)
    assert task.title == case.title
    assert task.acceptance_criteria.startswith(case.criteria_prefix)
    assert task.priority == case.priority
    assert task.sprint_id == sprint.id
    # Whatever the tracker stores, an agent must get plain prose.
    assert "<" not in task.description and "<" not in task.acceptance_criteria


async def test_subtasks_come_back_orderable(case):
    provider = case.provider
    sprint = await provider.get_active_sprint("")
    task = next(t for t in await provider.list_tasks(sprint)
                if t.id == case.multi_subtask)
    subs = normalize_subtasks(await provider.list_subtasks(task))
    assert [s.id for s in subs] == case.subtask_ids       # declared out of order
    assert [s.order for s in subs] == [1, 2]
    assert all(isinstance(s, SubtaskRef) for s in subs)


async def test_task_without_subtasks_returns_empty_not_error(case):
    """Empty means 'execute as one unit' — the implicit-single-subtask rule."""
    provider = case.provider
    sprint = await provider.get_active_sprint("")
    task = next(t for t in await provider.list_tasks(sprint) if t.id == case.plain)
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
