"""The friction pass: the five gaps real use exposed.

None of these is architecture. All five came from Feifei hitting them:

* `[cost $1.60]` on a subscription, where nothing was billed at all;
* a queued task that could not be changed or removed;
* every run starting from `main`, with no way to build on the previous one;
* worktrees and branches piling up with no safe way to clear them;
* `run show` not printing the goal you actually asked for.

The tests are here as one file because they are one release, and because a friction
fix that is not tested is a friction fix that comes back.
"""

from __future__ import annotations

import os
import subprocess

import pytest
from typer.testing import CliRunner

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.cli.main import app
from shellmate.core.events import utcnow
from shellmate.core.models import (
    DesiredState,
    Project,
    Run,
    RunState,
    Task,
    TaskState,
    Usage,
)
from shellmate.services.archive import Archiver, ArchiveRefused
from shellmate.services.bus import EventBus
from shellmate.services.display import ago, duration, usage_long, usage_short
from shellmate.services.workspace import WorkspaceManager, run_git

runner = CliRunner()


# ── honest cost display ─────────────────────────────────────────────────────
def test_tokens_lead_and_dollars_are_a_parenthetical():
    """A subscriber owes nothing; a bare `$1.60` says otherwise."""
    text = usage_short(Usage(tokens_in=9000, tokens_out=3400, cost_usd=1.6))
    assert text.startswith("12.4k tokens")
    assert "(~$1.60)" in text
    assert not text.startswith("$")


def test_the_long_form_says_what_the_dollar_figure_actually_is():
    text = usage_long(Usage(tokens_in=1000, tokens_out=500, cost_usd=0.42))
    assert "1,500 tokens" in text
    assert "estimate" in text
    assert "quota, not a bill" in text


def test_zero_usage_says_so_rather_than_showing_zero_dollars():
    assert usage_short(Usage()) == "no usage recorded"


def test_a_run_with_tokens_but_no_price_shows_no_dollars():
    """Some adapters report tokens and not cost. Inventing $0.00 would be a lie."""
    text = usage_short(Usage(tokens_in=500, tokens_out=100))
    assert "600 tokens" in text and "$" not in text


def test_durations_use_the_granularity_a_person_reads():
    assert duration(45) == "45s"
    assert duration(90) == "1m 30s"
    assert duration(3600) == "1h"
    assert duration(3600 * 5 + 60 * 14) == "5h 14m"
    assert duration(86400 * 3 + 3600 * 4) == "3d 4h"


def test_ago_is_forgiving_about_the_recent_past():
    from datetime import timedelta
    now = utcnow()
    assert ago(now, now) == "just now"
    assert ago(now - timedelta(minutes=20), now) == "20m ago"
    assert ago(None) == "never"


# ── the CLI surface ─────────────────────────────────────────────────────────
@pytest.fixture
def env(tmp_path):
    conf = tmp_path / "config.toml"
    conf.write_text(f'data_dir = "{tmp_path / "data"}"\n')
    repo = tmp_path / "proj"
    repo.mkdir()
    for args in (["git", "init", "-q"],
                 ["git", "symbolic-ref", "HEAD", "refs/heads/main"],
                 ["git", "config", "user.name", "T"],
                 ["git", "config", "user.email", "t@t"]):
        subprocess.run(args, cwd=repo, check=True, capture_output=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    runner.invoke(app, ["-c", str(conf), "project", "add", str(repo), "--agent", "mock"])
    return str(conf), repo


def submit(conf, *extra) -> str:
    result = runner.invoke(app, ["-c", conf, "task", "submit", "proj",
                                 "add rate limiting", *extra])
    assert result.exit_code == 0, result.output
    return result.output.split()[1]


def test_task_show_prints_the_goal_you_actually_wrote(env):
    """`run show` deliberately omits the prompt — it can be pages. This is where
    'what did I ask for?' gets answered."""
    conf, _ = env
    task_id = submit(conf)
    out = runner.invoke(app, ["-c", conf, "task", "show", task_id]).output
    assert "add rate limiting" in out
    assert "PENDING" in out and "no runs yet" in out


def test_a_task_can_be_found_by_its_id_suffix(env):
    conf, _ = env
    task_id = submit(conf)
    out = runner.invoke(app, ["-c", conf, "task", "show", task_id[-6:]]).output
    assert task_id in out


def test_a_queued_task_can_be_edited(env):
    conf, _ = env
    task_id = submit(conf)
    result = runner.invoke(app, ["-c", conf, "task", "edit", task_id,
                                 "--prompt", "add a token bucket instead",
                                 "--priority", "5"])
    assert result.exit_code == 0 and "prompt, priority" in result.output
    shown = runner.invoke(app, ["-c", conf, "task", "show", task_id]).output
    assert "token bucket" in shown and "priority 5" in shown


def test_editing_with_no_options_says_what_to_pass(env):
    conf, _ = env
    out = runner.invoke(app, ["-c", conf, "task", "edit", submit(conf)]).output
    assert "--prompt" in out and "--priority" in out


def test_a_queued_task_can_be_cancelled(env):
    conf, _ = env
    task_id = submit(conf)
    result = runner.invoke(app, ["-c", conf, "task", "cancel", task_id])
    assert "had not started" in result.output
    assert "CANCELLED" in runner.invoke(app, ["-c", conf, "task", "show", task_id]).output


def test_cancelling_twice_is_harmless(env):
    conf, _ = env
    task_id = submit(conf)
    runner.invoke(app, ["-c", conf, "task", "cancel", task_id])
    out = runner.invoke(app, ["-c", conf, "task", "cancel", task_id]).output
    assert "already CANCELLED" in out


def test_an_unknown_task_reference_says_so(env):
    conf, _ = env
    result = runner.invoke(app, ["-c", conf, "task", "show", "nope"])
    assert result.exit_code != 0
    assert "no task matching" in _flat(result.output)


def test_an_ambiguous_id_lists_the_candidates_rather_than_guessing(env, tmp_path):
    """Two tasks sharing a suffix is rare but not impossible, and guessing which one
    the operator meant is the wrong way to resolve it."""
    import asyncio

    conf, repo = env

    async def seed():
        store = SqliteStore(str(tmp_path / "data" / "shellmate.db"))
        await store.connect()
        await store.migrate()
        project = (await store.list_projects())[0]
        for prefix in ("aaa", "bbb"):
            task = Task(project_id=project.id, title="t", prompt="p")
            task.id = f"task_{prefix}_shared"
            await store.add_task(task)
        await store.close()

    asyncio.run(seed())
    result = runner.invoke(app, ["-c", conf, "task", "show", "_shared"])
    assert result.exit_code != 0
    flat = _flat(result.output)
    assert "matches 2 tasks" in flat
    assert "task_aaa_shared" in flat and "task_bbb_shared" in flat


def _flat(output: str) -> str:
    """rich wraps and boxes error messages; compare against a de-wrapped copy."""
    return " ".join(output.replace("│", " ").split())


def test_submitting_from_a_base_branch_that_does_not_exist_fails_immediately(env):
    """At the keyboard, not at 3am when the daemon picks it up."""
    conf, _ = env
    result = runner.invoke(app, ["-c", conf, "task", "submit", "proj", "x",
                                 "--base", "no-such-branch"])
    assert result.exit_code != 0
    assert "no branch 'no-such-branch'" in result.output


def test_a_task_can_build_on_a_previous_runs_branch(env):
    conf, repo = env
    subprocess.run(["git", "branch", "shellmate/run_abc"], cwd=repo, check=True)
    task_id = submit(conf, "--base", "shellmate/run_abc")
    out = runner.invoke(app, ["-c", conf, "task", "show", task_id]).output
    assert "shellmate/run_abc" in out


def test_without_a_base_the_task_says_it_starts_from_head(env):
    conf, _ = env
    out = runner.invoke(app, ["-c", conf, "task", "show", submit(conf)]).output
    assert "(project HEAD)" in out


# ── archiving ───────────────────────────────────────────────────────────────
@pytest.fixture
async def archive_env(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    await run_git("init", "-q", cwd=str(repo))
    await run_git("symbolic-ref", "HEAD", "refs/heads/main", cwd=str(repo))
    await run_git("config", "user.name", "T", cwd=str(repo))
    await run_git("config", "user.email", "t@t", cwd=str(repo))
    (repo / "a.txt").write_text("a\n")
    await run_git("add", "-A", cwd=str(repo))
    await run_git("commit", "-qm", "init", cwd=str(repo))

    store = SqliteStore(str(tmp_path / "a.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="p", path=str(repo))
    await store.upsert_project(project)
    task = Task(project_id=project.id, title="t", prompt="p")
    await store.add_task(task)

    workspace = WorkspaceManager(str(tmp_path / "worktrees"))
    archiver = Archiver(store, EventBus(store), workspace)

    async def make_run(*, state=RunState.COMPLETED, commit=True, pr_url=None) -> Run:
        run = Run(task_id=task.id, project_id=project.id, agent="mock", state=state,
                  pr_url=pr_url)
        path, branch = await workspace.create_worktree(str(repo), run.id)
        run.worktree_path, run.branch = path, branch
        if commit:
            (tmp_path / "worktrees" / run.id / "new.txt").write_text("work\n")
            await workspace.autosave(path, "agent work")
        await store.add_run(run)
        return run

    yield store, project, workspace, archiver, make_run, repo
    await store.close()


async def test_an_unmerged_unpushed_branch_is_refused_not_warned_about(archive_env):
    store, project, _, archiver, make_run, _ = archive_env
    run = await make_run()

    with pytest.raises(ArchiveRefused) as err:
        await archiver.archive(run, project)
    message = str(err.value)
    assert "only copy" in message
    assert "git log main.." in message        # tells you how to look first
    assert "--force" in message               # and how to proceed if you insist


async def test_force_archives_the_branch_that_was_refused(archive_env):
    store, project, workspace, archiver, make_run, repo = archive_env
    run = await make_run()
    result = await archiver.archive(run, project, force=True)
    assert result.worktree_removed and result.branch_deleted
    assert not await workspace.branch_exists(str(repo), run.branch)
    assert (await store.get_run(run.id)).worktree_path is None


async def test_a_merged_branch_archives_without_force(archive_env):
    store, project, workspace, archiver, make_run, repo = archive_env
    run = await make_run()
    await run_git("merge", "--no-ff", "-m", "merge", run.branch, cwd=str(repo))

    result = await archiver.archive(run, project)
    assert result.worktree_removed and result.branch_deleted


async def test_a_branch_with_an_open_pr_archives_because_the_remote_has_it(archive_env):
    _, project, _, archiver, make_run, _ = archive_env
    run = await make_run(pr_url="https://github.com/a/b/pull/7")
    result = await archiver.archive(run, project)
    assert result.branch_deleted


async def test_a_branch_with_nothing_on_it_archives_freely(archive_env):
    """An agent that produced no commits leaves nothing worth protecting."""
    _, project, _, archiver, make_run, _ = archive_env
    run = await make_run(commit=False)
    result = await archiver.archive(run, project)
    assert result.worktree_removed and result.branch_deleted


async def test_keep_branch_removes_only_the_worktree(archive_env):
    _, project, workspace, archiver, make_run, repo = archive_env
    run = await make_run()
    result = await archiver.archive(run, project, keep_branch=True)
    assert result.worktree_removed and not result.branch_deleted
    assert await workspace.branch_exists(str(repo), run.branch)


async def test_a_live_run_cannot_be_archived(archive_env):
    _, project, _, archiver, make_run, _ = archive_env
    run = await make_run(state=RunState.RUNNING)
    with pytest.raises(ArchiveRefused) as err:
        await archiver.archive(run, project)
    assert "only a finished run" in str(err.value)
    assert "run cancel" in str(err.value)


async def test_archiving_is_idempotent(archive_env):
    _, project, _, archiver, make_run, _ = archive_env
    run = await make_run(commit=False)
    await archiver.archive(run, project)
    again = await archiver.archive(run, project)      # worktree already gone
    assert again.worktree_removed is False


async def test_archivable_lists_only_finished_runs_still_holding_a_worktree(archive_env):
    _, _, _, archiver, make_run, _ = archive_env
    done = await make_run(commit=False)
    await make_run(state=RunState.RUNNING, commit=False)
    assert [r.id for r in await archiver.archivable()] == [done.id]


async def test_the_default_branch_is_read_not_assumed(archive_env):
    """This project's own repo is on `master`. Guessing `main` is how cleanup
    becomes data loss."""
    _, project, workspace, _, _, repo = archive_env
    assert await workspace.default_branch(str(repo)) == "main"
    await run_git("branch", "-m", "main", "trunk", cwd=str(repo))
    assert await workspace.default_branch(str(repo)) == "trunk"


# ── cancelling a live run ───────────────────────────────────────────────────
def test_cancelling_a_running_task_asks_its_run_to_stop(tmp_path):
    """It sets desired_state rather than killing: the supervisor owns that row and
    checkpoints on its way out.

    Synchronous, because the CLI owns its own event loop — the fixture data is seeded
    through a separate `asyncio.run`.
    """
    import asyncio

    async def seed() -> tuple[str, str]:
        store = SqliteStore(str(tmp_path / "shellmate.db"))
        await store.connect()
        await store.migrate()
        project = Project(name="p", path=str(tmp_path))
        await store.upsert_project(project)
        task = Task(project_id=project.id, title="t", prompt="p",
                    state=TaskState.RUNNING)
        await store.add_task(task)
        run = Run(task_id=task.id, project_id=project.id, agent="mock",
                  state=RunState.RUNNING)
        await store.add_run(run)
        await store.close()
        return task.id, run.id

    async def read(task_id, run_id):
        store = SqliteStore(str(tmp_path / "shellmate.db"))
        await store.connect()
        pair = ((await store.get_task(task_id)).state,
                (await store.get_run(run_id)).desired_state)
        await store.close()
        return pair

    task_id, run_id = asyncio.run(seed())
    conf = tmp_path / "config.toml"
    conf.write_text(f'data_dir = "{tmp_path}"\n')

    out = runner.invoke(app, ["-c", str(conf), "task", "cancel", task_id]).output
    assert "asked 1 run(s) to stop" in out
    assert "left in place" in out                    # branches are never destroyed here

    task_state, desired = asyncio.run(read(task_id, run_id))
    assert task_state is TaskState.CANCELLED
    assert desired is DesiredState.CANCELLED


def test_reregistering_a_project_reports_the_id_it_actually_kept(tmp_path, monkeypatch):
    """`project add` upserts on name, so a second call keeps the original id.

    Reporting the freshly-minted id instead would name a project that was never
    stored — and every run, task and worktree points at the one that was.
    """
    import subprocess
    import sys

    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["config", "user.name", "T"],
                 ["config", "user.email", "t@t"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    (repo / "README.md").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)

    cfg = tmp_path / "shellmate.toml"
    cfg.write_text(f'data_dir = "{tmp_path / "data"}"\n')
    env = {**os.environ, "SHELLMATE_CONFIG": str(cfg), "PYTHONPATH": "src"}

    def add() -> str:
        out = subprocess.run(
            [sys.executable, "-m", "shellmate.cli.main", "project", "add",
             str(repo), "--name", "app"],
            capture_output=True, text=True, env=env, check=True)
        return out.stdout

    first, second = add(), add()
    first_id = first.split("(")[1].split(")")[0]
    assert "registered" in first
    assert f"({first_id})" in second, "the second call invented a new id"
    assert "updated" in second


# ── reading the event log over someone's shoulder ───────────────────────────
def test_a_tool_call_says_which_tool_and_what_it_touched():
    """Before this it printed a truncated dict repr, so a screen of tool calls
    told you only that *something* was happening — which the scrolling already did."""
    from shellmate.services.display import event_summary
    line = event_summary("agent.tool.use",
                         {"tool": "Read", "summary": "src/views/MySpyView.vue",
                          "risk": "normal"})
    assert line == "Read  src/views/MySpyView.vue"


def test_usage_is_summed_rather_than_shown_as_three_fields():
    from shellmate.services.display import event_summary
    assert event_summary("agent.usage",
                         {"tokens_in": 50_000, "tokens_out": 3_000,
                          "cost_usd": 1.6}) == "53k tokens (~$1.60)"


def test_a_state_change_reads_as_one():
    from shellmate.services.display import event_summary
    assert event_summary("run.state_changed",
                         {"from": "RUNNING", "to": "FINALIZING",
                          "note": "agent done"}) == "RUNNING  FINALIZING  agent done"


def test_empty_fields_are_skipped_not_printed_as_none():
    from shellmate.services.display import event_summary
    assert event_summary("run.state_changed",
                         {"from": "QUEUED", "to": "PREPARING", "note": ""}) \
        == "QUEUED  PREPARING"


def test_an_uncurated_event_kind_still_shows_something():
    """Better a mess than a blank line — and the mess is a prompt to curate it."""
    from shellmate.services.display import event_summary
    assert event_summary("something.new", {"a": 1, "b": ""}) == "a=1"


def test_newlines_never_break_the_one_line_layout():
    from shellmate.services.display import event_summary
    assert "\n" not in event_summary("agent.done", {"result": "line one\nline two"})


# ── what a tool call is summarised as ───────────────────────────────────────
def test_each_tool_reports_the_field_worth_reading():
    from shellmate.adapters.agents.claude_code import tool_summary
    assert tool_summary("Read", {"file_path": "/w/src/App.vue"}) == "/w/src/App.vue"
    assert tool_summary("Bash", {"command": "npm run lint"}) == "npm run lint"
    assert tool_summary("Grep", {"pattern": "useResume", "path": "src"}) == "useResume src"
    assert tool_summary("WebFetch", {"url": "https://x.dev"}) == "https://x.dev"


def test_an_unknown_tool_falls_back_to_the_usual_suspects():
    from shellmate.adapters.agents.claude_code import tool_summary
    assert tool_summary("SomeNewTool", {"file_path": "a.ts"}) == "a.ts"
    assert tool_summary("SomeNewTool", {"nothing_useful": 1}) == ""


def test_a_long_path_keeps_the_end_which_is_the_part_that_differs():
    from shellmate.adapters.agents.claude_code import tool_summary
    long = "/Users/ws/.local/share/shellmate/worktrees/tx_83d0/" + "d/" * 40 + "Target.vue"
    out = tool_summary("Read", {"file_path": long})
    assert out.endswith("Target.vue") and len(out) <= 120


def test_a_tool_summary_is_bounded():
    from shellmate.adapters.agents.claude_code import tool_summary
    assert len(tool_summary("Bash", {"command": "x" * 5000})) <= 120
