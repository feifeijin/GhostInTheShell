"""ShellMate CLI: a thin client of the store (v0.1; REST client in v0.2 — ADR-0002).

Steering commands (pause/resume/cancel/answer/status) reuse the exact same
CommandHandler as the chat channels, so semantics never drift between surfaces.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer

from shellmate import __version__
from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core import fsm
from shellmate.core.models import (
    DesiredState,
    MergePolicy,
    Project,
    Task,
    TaskExecutionState,
    TaskState,
)
from shellmate.core.ports import InboundCommand
from shellmate.services import pidfile, reset, sprint_report
from shellmate.services.approval import ApprovalService
from shellmate.services.archive import Archiver, ArchiveRefused
from shellmate.services.bus import EventBus
from shellmate.services.commands import CommandHandler
from shellmate.services.config import (
    DEFAULT_LOCATIONS,
    Config,
    load_config,
    write_sample_config,
)
from shellmate.services.display import ago, event_summary, usage_long, usage_short
from shellmate.services.dry_run import plan_sprint, render
from shellmate.services.escalation import HUMAN_READABLE, EscalationService
from shellmate.services.scrum_registry import available_names, make_scrum_provider
from shellmate.services.workspace import GitError, WorkspaceManager

app = typer.Typer(help="ShellMate — supervisory control plane for coding agents",
                  no_args_is_help=True)
project_app = typer.Typer(help="Manage projects", no_args_is_help=True)
task_app = typer.Typer(help="Manage tasks", no_args_is_help=True)
run_app = typer.Typer(help="Steer runs", no_args_is_help=True)
events_app = typer.Typer(help="Inspect the event log", no_args_is_help=True)
daemon_app = typer.Typer(help="Run the daemon", no_args_is_help=True)
needs_app = typer.Typer(help="Things waiting on you", no_args_is_help=True)
sprint_app = typer.Typer(help="Sprints and their artifacts", no_args_is_help=True)
app.add_typer(project_app, name="project")
app.add_typer(task_app, name="task")
app.add_typer(run_app, name="run")
app.add_typer(events_app, name="events")
app.add_typer(daemon_app, name="daemon")
app.add_typer(needs_app, name="needs-me")
app.add_typer(sprint_app, name="sprint")

_state: dict = {"config": None}


@app.callback()
def _main(config: str | None = typer.Option(None, "--config", "-c",
                                               help="Path to config TOML")) -> None:
    _state["config"] = config


def _cfg() -> Config:
    return load_config(_state["config"])


def _run(coro):
    return asyncio.run(coro)


async def _open_store(cfg: Config) -> SqliteStore:
    store = SqliteStore(cfg.db_path)
    await store.connect()
    await store.migrate()
    return store


async def _steer(verb: str, args: list[str]) -> str:
    cfg = _cfg()
    store = await _open_store(cfg)
    try:
        handler = CommandHandler(store, EventBus(store))
        return await handler.handle(InboundCommand(
            verb=verb, args=args, raw=f"{verb} {' '.join(args)}",
            channel="cli", sender="local"))
    finally:
        await store.close()


# -- top level ---------------------------------------------------------------
@app.command()
def version() -> None:
    """Print the ShellMate version."""
    typer.echo(f"shellmate {__version__}")


@app.command()
def init(path: str | None = typer.Option(None, help="Config file to create")) -> None:
    """Create a sample config and the data directory."""
    target = Path(path).expanduser() if path else DEFAULT_LOCATIONS[-1]
    write_sample_config(target)
    cfg = load_config(str(target))
    cfg.data_path.mkdir(parents=True, exist_ok=True)
    typer.echo(f"config: {target}")
    typer.echo(f"data:   {cfg.data_path}")
    typer.echo("next:   shellmate project add <path>  →  shellmate task submit …  "
               "→  shellmate daemon run")


@app.command()
def status() -> None:
    """Overview of tasks and in-flight runs."""
    typer.echo(_run(_steer("status", [])))
    # Shown on every status because an absent ceiling is the kind of thing you want
    # to notice before an overnight run, not after one.
    typer.echo(f"budget: {_cfg().budget.describe()}")


# -- project -----------------------------------------------------------------
@project_app.command("add")
def project_add(
    path: str = typer.Argument(..., help="Path to a git repository"),
    name: str | None = typer.Option(None, help="Project name (default: dir name)"),
    agent: str = typer.Option("claude-code", help="Default agent"),
    gate: list[str] = typer.Option([], help="Gate command (repeatable)"),  # noqa: B008 - typer idiom
    publish: bool = typer.Option(False, "--publish/--no-publish",
                                 help="Push the run's branch and open a PR when gates pass"),
    remote: str = typer.Option("origin", help="Remote to push to"),
    base: str | None = typer.Option(None, help="PR base branch (default: repo default)"),
    merge_policy: str = typer.Option(
        "manual", help="manual | auto_when_green — auto is solo-mode only and still "
                       "requires green CI, no conflicts and no unresolved feedback"),
    merge_method: str = typer.Option("squash", help="squash | merge | rebase"),
    ci_watch: bool = typer.Option(
        False, "--ci-watch/--no-ci-watch",
        help="Watch the PR's CI and queue a fix task when it goes red"),
    require_approval: bool = typer.Option(
        False, "--require-approval/--no-require-approval",
        help="Ask before pushing. The work still happens unattended."),
    share: list[str] = typer.Option(  # noqa: B008 - typer idiom
        [], "--share",
        help="Gitignored path to symlink into every worktree, e.g. node_modules. "
             "Without it the agent has no toolchain and no gate can run. Repeatable."),
) -> None:
    """Register a project (must be a git repo with at least one commit)."""
    resolved = str(Path(path).expanduser().resolve())
    try:
        policy = MergePolicy(merge_policy)
    except ValueError as exc:
        raise typer.BadParameter(
            f"merge_policy must be one of {[m.value for m in MergePolicy]}") from exc
    if merge_method not in {"squash", "merge", "rebase"}:
        raise typer.BadParameter("merge_method must be squash, merge or rebase")

    async def go() -> str:
        cfg = _cfg()
        try:
            await WorkspaceManager(cfg.worktrees_dir).validate_project(resolved)
        except GitError as exc:
            raise typer.BadParameter(str(exc)) from exc
        store = await _open_store(cfg)
        try:
            project = Project(name=name or Path(resolved).name, path=resolved,
                              default_agent=agent, gates=list(gate),
                              publish=publish, remote=remote, base_branch=base,
                              merge_policy=policy, merge_method=merge_method,
                              ci_watch=ci_watch, require_approval=require_approval,
                              share_paths=list(share))
            await store.upsert_project(project)
            # Read it back rather than reporting the object we just built: the
            # upsert conflicts on *name*, so re-registering an existing project
            # keeps its original id — and every run, task and worktree already
            # points at that one. Printing the discarded id sends you looking for
            # a project that was never stored.
            stored = await store.get_project(project.name) or project
            verb = "registered" if stored.id == project.id else "updated"
            extra = (f"; publishes to {remote}" + (f" (base {base})" if base else "")
                     if publish else "; publishing off")
            if ci_watch:
                extra += "; watches CI and queues fixes"
            if require_approval:
                extra += "; asks before pushing"
            if share:
                extra += f"; shares {', '.join(share)} into each worktree"
            if policy is MergePolicy.AUTO_WHEN_GREEN:
                extra += f"; auto-merge ({merge_method}) when green, solo mode only"
            return f"project '{stored.name}' {verb} ({stored.id}){extra}"
        finally:
            await store.close()
    typer.echo(_run(go()))


@project_app.command("list")
def project_list() -> None:
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            projects = await store.list_projects()
            if not projects:
                return "no projects registered"
            return "\n".join(f"{p.name:20} agent={p.default_agent:12} "
                             f"gates={len(p.gates)} "
                             f"publish={'yes' if p.publish else 'no':3} {p.path}"
                             for p in projects)
        finally:
            await store.close()
    typer.echo(_run(go()))


# -- task --------------------------------------------------------------------
@task_app.command("submit")
def task_submit(
    project: str = typer.Argument(..., help="Project name or id"),
    prompt: str = typer.Argument(..., help="What the agent should do"),
    title: str | None = typer.Option(None, help="Short title"),
    agent: str | None = typer.Option(None, help="Override the project's agent"),
    priority: int = typer.Option(100, help="Lower dispatches first"),
    base: str | None = typer.Option(
        None, "--base",
        help="Branch to start from (default: the project's HEAD). Use a previous "
             "run's branch to build on top of it instead of starting over."),
    max_tokens: int | None = typer.Option(
        None, "--max-tokens",
        help="Stop this task after N tokens (default: [budget] max_tokens)."),
    max_cost: float | None = typer.Option(
        None, "--max-cost",
        help="Stop this task after N USD, at list API prices."),
) -> None:
    """Queue a task; the daemon dispatches it when capacity and quota allow."""
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            proj = await store.get_project(project)
            if proj is None:
                raise typer.BadParameter(f"no project '{project}'")
            if base:
                # Check now, while the person is still at the keyboard, rather than
                # when the daemon picks the task up at 3am.
                workspace = WorkspaceManager(_cfg().worktrees_dir)
                if not await workspace.branch_exists(proj.path, base):
                    raise typer.BadParameter(
                        f"no branch '{base}' in {proj.path} — "
                        f"`git -C {proj.path} branch` to see what is there")
            task = Task(project_id=proj.id, title=title or prompt[:60], prompt=prompt,
                        agent=agent, priority=priority, base_ref=base or "",
                        max_tokens=max_tokens, max_cost_usd=max_cost)
            await store.add_task(task)
            where = f" from {base}" if base else ""
            ceiling = _cfg().budget.run_budget(max_tokens=max_tokens,
                                               max_cost_usd=max_cost)
            cap = ("uncapped" if ceiling.is_unlimited() else
                   " / ".join(p for p in (
                       f"{ceiling.max_tokens:,} tok" if ceiling.max_tokens else "",
                       f"${ceiling.max_cost_usd:.2f}" if ceiling.max_cost_usd else "")
                       if p))
            return (f"queued {task.id} on '{proj.name}'{where} "
                    f"(priority {priority}, {cap})")
        finally:
            await store.close()
    typer.echo(_run(go()))


@task_app.command("list")
def task_list() -> None:
    typer.echo(_run(_steer("tasks", [])))


@task_app.command("show")
def task_show(task_id: str = typer.Argument(..., help="Task id, or a unique suffix")) -> None:
    """Everything about one task, including the goal you actually wrote.

    `run show` deliberately does not print the prompt — it can be pages long. This is
    where you go when you have forgotten what you asked for.
    """
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            task = await _find_task(store, task_id)
            project = await store.get_project(task.project_id)
            runs = await store.list_runs(task_id=task.id)
            lines = [f"task     {task.id}  [{task.state.value}]",
                     f"project  {project.name if project else task.project_id}",
                     f"title    {task.title}",
                     f"agent    {task.agent or '(project default)'}"
                     f"   priority {task.priority}",
                     f"base     {task.base_ref or '(project HEAD)'}",
                     f"created  {ago(task.created_at)}",
                     "",
                     "--- goal ---",
                     task.prompt,
                     ""]
            if runs:
                lines.append("--- runs ---")
                lines += [f"{r.id} {r.state.value:14} {usage_short(r.usage)}"
                          f"  {r.pr_url or r.branch or ''}" for r in runs]
            else:
                lines.append("no runs yet")
            return "\n".join(lines)
        finally:
            await store.close()
    typer.echo(_run(go()))


@task_app.command("edit")
def task_edit(
    task_id: str = typer.Argument(...),
    prompt: str | None = typer.Option(None, help="Replace the goal"),
    title: str | None = typer.Option(None),
    priority: int | None = typer.Option(None, help="Lower dispatches first"),
    agent: str | None = typer.Option(None),
    base: str | None = typer.Option(None, "--base", help="Branch to start from"),
) -> None:
    """Change a task that has not started yet.

    Editing a *running* task is refused. The agent already has the old prompt in its
    context and the ledger already records the old goal; changing the row underneath
    it would produce a run whose history disagrees with its instructions. Cancel it
    and submit a new one instead — that is one command more and no ambiguity.
    """
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            task = await _find_task(store, task_id)
            if task.state is not TaskState.PENDING:
                return (f"{task.id} is {task.state.value}, not PENDING — a task that "
                        f"has started cannot be edited.\n"
                        f"Cancel it (`shellmate task cancel {task.id}`) and submit a "
                        f"new one, or steer the run: `shellmate run answer {task.id}`")
            changed = []
            for field, value in (("prompt", prompt), ("title", title),
                                 ("priority", priority), ("agent", agent),
                                 ("base_ref", base)):
                if value is not None:
                    setattr(task, field, value)
                    changed.append(field)
            if not changed:
                return ("nothing to change — pass --prompt, --title, --priority, "
                        "--agent or --base")
            await store.update_task(task)
            return f"{task.id} updated ({', '.join(changed)})"
        finally:
            await store.close()
    typer.echo(_run(go()))


@task_app.command("cancel")
def task_cancel(task_id: str = typer.Argument(...)) -> None:
    """Remove a queued task, or cancel a running one along with its run."""
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            task = await _find_task(store, task_id)
            if task.state in (TaskState.COMPLETED, TaskState.FAILED,
                              TaskState.CANCELLED):
                return f"{task.id} is already {task.state.value}"

            runs = [r for r in await store.list_runs(task_id=task.id)
                    if r.state not in fsm.TERMINAL_STATES]
            task.state = TaskState.CANCELLED
            await store.update_task(task)
            await _emit_task_cancelled(store, task)
            if not runs:
                return f"{task.id} cancelled (it had not started)"

            # A live run is cancelled through desired_state, not by killing it: the
            # supervisor owns that row and will checkpoint on its way out.
            for run in runs:
                run.desired_state = DesiredState.CANCELLED
                await store.update_run(run)
            return (f"{task.id} cancelled; asked {len(runs)} run(s) to stop.\n"
                    f"Their branches are left in place — `git branch -D` when you "
                    f"have looked at them.")
        finally:
            await store.close()
    typer.echo(_run(go()))


async def _find_task(store, ref: str) -> Task:
    """Look up by full id or unique suffix, the way `run show` already does."""
    task = await store.get_task(ref)
    if task is not None:
        return task
    matches = [t for t in await store.list_tasks() if t.id.endswith(ref)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise typer.BadParameter(f"no task matching '{ref}'")
    raise typer.BadParameter(
        f"'{ref}' matches {len(matches)} tasks: " + ", ".join(t.id for t in matches))


async def _emit_task_cancelled(store, task: Task) -> None:
    from shellmate.core.events import EventKind, PlatformEvent
    await EventBus(store).publish(PlatformEvent(
        kind=EventKind.TASK_STATE, task_id=task.id, project_id=task.project_id,
        data={"to": task.state.value, "note": "cancelled by the operator"}))


# -- run ---------------------------------------------------------------------
@run_app.command("list")
def run_list(all: bool = typer.Option(False, "--all", help="Include finished runs")) -> None:
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            runs = await store.list_runs()
            if not all:
                runs = [r for r in runs if r.state not in fsm.TERMINAL_STATES]
            if not runs:
                return "no runs"
            lines = []
            for r in runs:
                extra = f" resume~{r.resume_at.strftime('%H:%M')}" if r.resume_at else ""
                lines.append(f"{r.id} {r.state.value:14} attempt={r.attempt} "
                             f"{usage_short(r.usage)}{extra} branch={r.branch}")
            return "\n".join(lines)
        finally:
            await store.close()
    typer.echo(_run(go()))


@run_app.command("show")
def run_show(run_id: str) -> None:
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            runs = await store.list_runs()
            matches = [r for r in runs if r.id == run_id or r.id.endswith(run_id)]
            if len(matches) != 1:
                return f"need exactly one match for '{run_id}', got {len(matches)}"
            r = matches[0]
            lines = [f"run       {r.id}  ({r.state.value}, desired {r.desired_state.value})",
                     f"task      {r.task_id}  attempt {r.attempt}",
                     f"agent     {r.agent}  session={r.session_id} "
                     f"resumable={r.session_resumable}",
                     f"worktree  {r.worktree_path}",
                     f"branch    {r.branch}",
                     f"usage     {usage_long(r.usage)}",
                     f"error     {r.error or '-'}"]
            if r.pr_url or r.published_branch:
                lines.append(f"published {r.published_branch or '-'}  {r.pr_url or ''}")
            if r.resume_at:
                lines.append(f"resume_at {r.resume_at.isoformat()}")
            if r.pending_question:
                lines.append(f"question  {r.pending_question}")
            lines.append("--- recent events ---")
            for ev in await store.tail_events(12, run_id=r.id):
                lines.append(f"{ev.ts.strftime('%m-%d %H:%M:%S')} {ev.kind} "
                             f"{str(ev.data)[:90]}")
            return "\n".join(lines)
        finally:
            await store.close()
    typer.echo(_run(go()))


@run_app.command("ledger")
def run_ledger(run_id: str) -> None:
    """Print a run's ledger: its goal, plan, progress and open questions."""
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            runs = await store.list_runs()
            matches = [r for r in runs if r.id == run_id or r.id.endswith(run_id)]
            if len(matches) != 1:
                return f"need exactly one match for '{run_id}', got {len(matches)}"
            run = matches[0]
            if run.worktree_path:
                from shellmate.services.ledger import Ledger
                text = Ledger(run.worktree_path).read()
                if text:
                    return text
            ckpt = await store.latest_checkpoint(run.id)  # worktree gone: use snapshot
            if ckpt and ckpt.ledger:
                return ckpt.ledger
            task = await store.get_task(run.task_id)
            return f"no ledger yet. original goal:\n\n{task.prompt}" if task else "no ledger"
        finally:
            await store.close()
    typer.echo(_run(go()))


@run_app.command("pause")
def run_pause(run_id: str) -> None:
    typer.echo(_run(_steer("pause", [run_id])))


@run_app.command("resume")
def run_resume(run_id: str) -> None:
    typer.echo(_run(_steer("resume", [run_id])))


@run_app.command("cancel")
def run_cancel(run_id: str) -> None:
    typer.echo(_run(_steer("cancel", [run_id])))


@run_app.command("answer")
def run_answer(run_id: str, text: str) -> None:
    typer.echo(_run(_steer("answer", [run_id, text])))


# -- events ------------------------------------------------------------------
@events_app.command("tail")
def events_tail(n: int = typer.Option(30, "-n"),
                run_id: str | None = typer.Option(None, "--run"),
                agent: bool = typer.Option(
                    False, "--agent",
                    help="Only what the agent did — hide your own CLI commands"),
                raw: bool = typer.Option(False, "--raw",
                                         help="Print the full event payload")) -> None:
    """Recent events, newest last."""
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            # Over-fetch when filtering, or `-n 30` returns 30 rows of which four
            # are the agent and the rest are your own `status` calls.
            events = await store.tail_events(n * 6 if agent else n, run_id=run_id)
            if agent:
                events = [e for e in events if e.run_id][-n:]
            if not events:
                return "no events"
            return "\n".join(
                f"{e.ts.strftime('%m-%d %H:%M:%S')} {e.kind:20} "
                f"{(e.run_id or '-')[-8:]:8} "
                + (str(e.data) if raw else event_summary(e.kind, e.data))[:96]
                for e in events)
        finally:
            await store.close()
    typer.echo(_run(go()))


@run_app.command("archive")
def run_archive(
    run_id: str = typer.Argument(..., help="Run id, or a unique suffix. 'all' sweeps."),
    force: bool = typer.Option(False, "--force",
                               help="Delete even an unmerged, unpushed branch"),
    keep_branch: bool = typer.Option(False, "--keep-branch",
                                     help="Remove the worktree, leave the branch"),
) -> None:
    """Remove a finished run's worktree and branch.

    Refuses if the branch is unmerged and was never pushed — that would delete the
    only copy of the work. The refusal tells you how to look at it first.
    """
    async def go() -> str:
        cfg = _cfg()
        store = await _open_store(cfg)
        try:
            archiver = Archiver(store, EventBus(store),
                                WorkspaceManager(cfg.worktrees_dir))
            runs = (await archiver.archivable() if run_id == "all"
                    else [await _find_run(store, run_id)])
            if not runs:
                return "nothing to archive — no finished run is still holding a worktree"

            out, refused = [], []
            for run in runs:
                project = await store.get_project(run.project_id)
                if project is None:
                    refused.append(f"{run.id}: its project is gone")
                    continue
                try:
                    out.append(str(await archiver.archive(
                        run, project, force=force, keep_branch=keep_branch)))
                except ArchiveRefused as exc:
                    refused.append(f"{run.id}: {exc}")
            lines = out + ([""] + refused if refused else [])
            return "\n".join(lines) or "nothing to do"
        finally:
            await store.close()
    typer.echo(_run(go()))


async def _find_run(store, ref: str):
    runs = await store.list_runs()
    matches = [r for r in runs if r.id == ref or r.id.endswith(ref)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise typer.BadParameter(f"no run matching '{ref}'")
    raise typer.BadParameter(
        f"'{ref}' matches {len(matches)} runs: " + ", ".join(r.id for r in matches))


@app.command("stop")
def stop(
    now: bool = typer.Option(
        False, "--now",
        help="Kill immediately, agents included. Loses work since the last "
             "checkpoint; the branch and earlier checkpoints survive."),
    grace: float = typer.Option(10.0, help="Seconds to wait before SIGKILL with --now"),
) -> None:
    """Stop the daemon.

    Unlike `run cancel`, this does not need the daemon's cooperation — cancel writes
    an intent that a supervisor honours between agent stretches, which is no use when
    the agent mid-stretch is the thing spending your quota.
    """
    cfg = _cfg()
    result = pidfile.stop(str(cfg.data_path), force=now, grace_s=grace)
    typer.echo(str(result))
    if result.found and not result.stopped and not now:
        typer.echo("  `shellmate stop --now` if you need it gone this second")


@app.command("reset")
def reset_cmd(
    yes: bool = typer.Option(False, "--yes", "-y",
                             help="Actually do it. Without this, prints the plan."),
) -> None:
    """Throw away everything ShellMate created, so the next test starts clean.

    Removes the worktrees, the branches this database says ShellMate made, and the
    database itself. Leaves your repository alone — including .shellmate/sprint.yaml,
    which is your sprint definition rather than an execution of it.

    Branches that were pushed are kept and listed: deleting the local copy of
    something a colleague may be reviewing is not cleanup.
    """
    async def go() -> tuple[str, object]:
        cfg = _cfg()
        store = await _open_store(cfg)
        try:
            p = await reset.plan(store, str(cfg.data_path))
            if not yes or p.blocked or p.is_empty:
                return reset.render(p), p
        finally:
            await store.close()
        # The store is closed before the file is deleted: unlinking a database with
        # an open connection leaves the WAL behind and the next open half-recovers it.
        return "\n".join(await reset.apply(p, str(cfg.data_path))), p

    text, p = _run(go())
    typer.echo(text)
    if yes and not getattr(p, "blocked", "") and not getattr(p, "is_empty", True):
        typer.echo("\nre-register your projects with `shellmate project add ...`")


# -- approvals ---------------------------------------------------------------
@app.command("approvals")
def approvals_list() -> None:
    """Runs waiting for your permission to push."""
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            pending = await ApprovalService(store, EventBus(store)).pending()
            if not pending:
                return "nothing is waiting for your approval"
            return "\n".join([*(p.summary() for p in pending), "",
                              "shellmate approve <id>   |   shellmate deny <id>"])
        finally:
            await store.close()
    typer.echo(_run(go()))


@app.command("approve")
def approve(run_id: str = typer.Argument(..., help="Run id, or a unique suffix"),
            note: str = typer.Option("", "--note", "-n")) -> None:
    """Let a run push its branch and open its pull request."""
    typer.echo(_run(_decide(run_id, True, note)))


@app.command("deny")
def deny(run_id: str = typer.Argument(...),
         note: str = typer.Option("", "--note", "-n",
                                  help="Why. Recorded, and shown in the run's history.")
         ) -> None:
    """Decline the push. The run completes and the branch stays for you to inspect."""
    typer.echo(_run(_decide(run_id, False, note)))


async def _decide(run_id: str, granted: bool, note: str) -> str:
    store = await _open_store(_cfg())
    try:
        service = ApprovalService(store, EventBus(store))
        try:
            run = await service.find(run_id)
        except ValueError as exc:
            return str(exc)
        await service.decide(run, granted, note, by="cli")
        if granted:
            return f"{run.id} approved — it will push shortly"
        return (f"{run.id} denied; the run finishes without publishing.\n"
                f"branch {run.branch} is still there if you want it")
    finally:
        await store.close()


# -- the escalation inbox ----------------------------------------------------
# Named for what it means to the person, not for what it is to the system: this is
# the list of things that are stuck on *you*. If it is empty, ShellMate is working.
@needs_app.command("list")
def needs_list(project: str | None = typer.Option(None, help="Limit to one project")) -> None:
    """What is waiting on you."""
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            svc = EscalationService(store, EventBus(store))
            proj = await store.get_project(project) if project else None
            items = await svc.inbox(proj.id if proj else None)
            if not items:
                return "nothing needs you — ShellMate is working"
            lines = []
            for item in items:
                waited = ago(item.execution.escalated_at)
                lines.append(f"{item.id}  {item.title[:40]:40} {item.summary} ({waited})")
            lines.append("")
            lines.append("shellmate needs-me show <id>    to see the full context")
            return "\n".join(lines)
        finally:
            await store.close()
    typer.echo(_run(go()))


@needs_app.command("show")
def needs_show(execution_id: str = typer.Argument(...)) -> None:
    """The full context for one escalation, including any drafted reply."""
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            tx = await store.get_task_execution(execution_id)
            if tx is None:
                return f"no such task execution: {execution_id}"
            reason = tx.escalation_reason
            lines = [f"{tx.title or tx.external_task_id}  [{tx.external_task_id}]",
                     f"state      {tx.state.value}"
                     + (f" (was {tx.state_before_escalation.value})"
                        if tx.state_before_escalation else ""),
                     f"reason     {HUMAN_READABLE.get(reason, '-') if reason else '-'}",
                     f"branch     {tx.branch or '-'}",
                     f"pull req   {tx.pr_url or '-'}",
                     f"worktree   {tx.worktree_path or '-'}",
                     "",
                     tx.escalation_detail or "(no detail recorded)"]
            if tx.escalation_draft:
                lines += ["", "── drafted reply — ShellMate will NOT send this ──",
                          tx.escalation_draft]
            lines += ["", f"resume:  shellmate needs-me resolve {tx.id} --note \"...\"",
                      f"drop it: shellmate needs-me cancel {tx.id}"]
            return "\n".join(lines)
        finally:
            await store.close()
    typer.echo(_run(go()))


@needs_app.command("resolve")
def needs_resolve(
    execution_id: str = typer.Argument(...),
    note: str = typer.Option("", "--note", "-n",
                             help="What you decided. This is given to the agent as "
                                  "authoritative guidance — without it, it will "
                                  "likely get stuck the same way again."),
) -> None:
    """Hand the task back to ShellMate, resuming where it stopped."""
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            tx = await store.get_task_execution(execution_id)
            if tx is None:
                return f"no such task execution: {execution_id}"
            if tx.state.value == "AWAITING_MERGE":
                return (f"{tx.id} is waiting on your merge button — nothing to resolve.\n"
                        f"Merge it wherever you normally do"
                        + (f" ({tx.pr_url})" if tx.pr_url else
                           f" (branch {tx.branch})")
                        + "; ShellMate notices on its own.")
            if tx.state.value != "NEEDS_HUMAN":
                return f"{tx.id} is {tx.state.value}, not waiting on you"
            svc = EscalationService(store, EventBus(store))
            tx = await svc.resolve(tx, note)
            return f"{tx.id} resumed as {tx.state.value}"
        finally:
            await store.close()
    typer.echo(_run(go()))


@needs_app.command("pause")
def needs_pause(execution_id: str = typer.Argument(..., help="Task execution id"),
                note: str = typer.Option("", "--note", "-n")) -> None:
    """Park a task. Nothing is undone; resume it with `needs-me resolve`.

    Use this to watch one task through the pipeline without a second one competing
    for the sprint's slot. Unlike `cancel`, this is reversible: the branch, the
    worktree and the ledger stay exactly as the agent left them.
    """
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            tx = await store.get_task_execution(execution_id)
            if tx is None:
                return f"no such task execution: {execution_id}"
            was = tx.state.value
            tx = await EscalationService(store, EventBus(store)).pause(tx, note)
            if tx.state is not TaskExecutionState.BLOCKED:
                return f"{tx.id} is {was}; nothing to pause"
            return (f"{tx.id} paused (was {was}); branch {tx.branch or '-'} untouched\n"
                    f"resume: shellmate needs-me resolve {tx.id}")
        finally:
            await store.close()
    typer.echo(_run(go()))


@needs_app.command("cancel")
def needs_cancel(execution_id: str = typer.Argument(...),
                 note: str = typer.Option("", "--note", "-n")) -> None:
    """Stop work on this task. The branch is left alone for you to inspect."""
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            tx = await store.get_task_execution(execution_id)
            if tx is None:
                return f"no such task execution: {execution_id}"
            svc = EscalationService(store, EventBus(store))
            tx = await svc.cancel(tx, note)
            return (f"{tx.id} cancelled; branch {tx.branch or '-'} left in place")
        finally:
            await store.close()
    typer.echo(_run(go()))


# -- sprints -----------------------------------------------------------------
@sprint_app.command("status")
def sprint_status(project: str | None = typer.Option(None)) -> None:
    """Where each sprint stands, and how often it has needed you."""
    async def go() -> str:
        store = await _open_store(_cfg())
        try:
            proj = await store.get_project(project) if project else None
            sprints = await store.list_sprint_executions(
                project_id=proj.id if proj else None)
            if not sprints:
                return "no sprints yet — point a ScrumProvider at a project first"
            out = []
            for sx in sprints:
                executions = await store.list_task_executions(sx.id)
                events = await store.tail_events(5000, project_id=sx.project_id)
                m = sprint_report.compute_metrics(events, executions)
                out.append(f"{sx.sprint_name or sx.external_sprint_id}  [{sx.state.value}]"
                           f"  {m.tasks_done}/{m.tasks_total} done"
                           f"  · needed you {m.interventions}×"
                           f"  · {m.zero_intervention_share:.0%} ran clean")
            return "\n".join(out)
        finally:
            await store.close()
    typer.echo(_run(go()))


@sprint_app.command("plan")
def sprint_plan(
    project: str | None = typer.Argument(None, help="Project name or id"),
    prompts: bool = typer.Option(True, "--prompts/--no-prompts",
                                 help="Print the exact prompts the agents would get"),
    task: str = typer.Option("", "--task",
                             help="Only show this external task id"),
) -> None:
    """Show what the next tick would do — for zero tokens.

    A dry run: it reads the sprint, works out which task goes next, derives the
    branch name, and prints the exact prompts the developer and reviewer would
    receive. It writes nothing — no worktree, no branch, no agent — so it is safe
    to run while the daemon is working.
    """
    async def go() -> str:
        cfg = _cfg()
        store = await _open_store(cfg)
        try:
            provider = make_scrum_provider(cfg.scrum.provider or "file")
            if provider is None:
                return (f"unknown scrum provider {cfg.scrum.provider!r} — "
                        f"available: {', '.join(available_names())}")
            projects = await store.list_projects()
            if project:
                one = await store.get_project(project)
                if one is None:
                    return f"no project '{project}'"
                projects = [one]
            if not projects:
                return "no projects registered"

            out = []
            for proj in projects:
                plan = await plan_sprint(
                    store, provider, proj,
                    include_prompts=prompts, only_task=task,
                    max_concurrent_tasks=cfg.scrum.max_concurrent_tasks,
                    mode=cfg.scrum.mode,
                    budget=cfg.budget.describe())
                if plan.sprint is None and len(projects) > 1:
                    continue          # sweeping: stay quiet about repos with no sprint
                out.append(render(plan, show_prompts=prompts))
            return "\n\n".join(out) or "no project has an active sprint"
        finally:
            await store.close()
    typer.echo(_run(go()))


@sprint_app.command("report")
def sprint_report_cmd(
    sprint: str | None = typer.Argument(None, help="Sprint execution id or name"),
) -> None:
    """Write the Demo Brief and Retro Draft for a sprint."""
    async def go() -> str:
        cfg = _cfg()
        store = await _open_store(cfg)
        try:
            sprints = await store.list_sprint_executions()
            if sprint:
                sprints = [s for s in sprints
                           if sprint in (s.id, s.sprint_name, s.external_sprint_id)]
            if not sprints:
                return f"no sprint matching {sprint!r}" if sprint else "no sprints yet"
            written = []
            for sx in sprints:
                written += await sprint_report.write(store, sx, str(cfg.data_path))
            return "written:\n" + "\n".join(f"  {p}" for p in written)
        finally:
            await store.close()
    typer.echo(_run(go()))


# -- daemon ------------------------------------------------------------------
@daemon_app.command("run")
def daemon_run() -> None:
    """Run the daemon in the foreground (systemd's job in production)."""
    from shellmate.daemon import main as daemon_main
    daemon_main(_state["config"])


if __name__ == "__main__":
    app()
