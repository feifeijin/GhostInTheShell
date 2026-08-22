"""RunSupervisor: one reconciliation loop per run — the heart of ShellMate.

The loop reads the run's state + the human's desired state from the store, observes
the agent through its normalized event stream, executes FSM transitions inside the
store, publishes facts, and acts: checkpoint, wait, resume, escalate, finalize.

Design notes:
- The supervisor owns its run row exclusively while active. During wait states it
  only *reads*; the CLI/channels write ``desired_state`` and ``answer`` then.
- Session event streams are pumped into a queue by a background task, so timeouts
  on ``queue.get`` never cancel the underlying generator (which would kill the
  stream mid-flight).
- On daemon shutdown (CancelledError) the supervisor checkpoints and leaves the
  persisted state untouched — adoption on the next start continues the run.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from pathlib import Path

from shellmate.core import fsm
from shellmate.core.events import AgentEvent, AgentEventType, EventKind, PlatformEvent, utcnow
from shellmate.core.models import Budget, DesiredState, Run, RunState, TaskState
from shellmate.core.policy import (
    budget_violation,
    gates_may_retry,
    is_fatal,
    remedy_for,
    should_retry,
    task_budget_violation,
)
from shellmate.core.ports import (
    AgentCapability,
    Notification,
    PublishError,
    StartContext,
    StateStore,
)
from shellmate.services.approval import ApprovalService
from shellmate.services.bus import EventBus
from shellmate.services.checkpoint import Checkpointer
from shellmate.services.gates import run_gates
from shellmate.services.ledger import SYSTEM_APPEND, Ledger
from shellmate.services.notify import Notifier
from shellmate.services.publish import Publisher
from shellmate.services.quota import QuotaTracker
from shellmate.services.registry import AgentRegistry
from shellmate.services.roles import policy_for
from shellmate.services.workspace import WorkspaceManager
from shellmate.sessions.transcript import TranscriptWriter

log = logging.getLogger(__name__)

S = RunState
_END = object()


@dataclass
class SupervisorConfig:
    poll_interval_s: float = 2.0
    event_wait_timeout_s: float = 20.0
    periodic_checkpoint_s: float = 900.0
    gate_timeout_s: float = 600.0
    permission_mode: str = "acceptEdits"
    probe_backoff_s: float = 120.0


@dataclass
class Deps:
    store: StateStore
    bus: EventBus
    workspace: WorkspaceManager
    checkpointer: Checkpointer
    quota: QuotaTracker
    notifier: Notifier
    registry: AgentRegistry
    transcripts_dir: str
    approvals: ApprovalService | None = None
    cfg: SupervisorConfig = field(default_factory=SupervisorConfig)
    publisher: Publisher | None = None  # None -> publishing disabled platform-wide


class Outcome(Enum):
    DONE = "done"
    LIMIT = "limit"
    QUESTION = "question"
    ERROR = "error"
    ENDED = "ended"
    INTERRUPTED = "interrupted"  # pause/cancel honored mid-stretch


_VERDICTS = {
    AgentEventType.LIMIT_REACHED: Outcome.LIMIT,
    AgentEventType.QUESTION: Outcome.QUESTION,
    AgentEventType.DONE: Outcome.DONE,
    AgentEventType.ERROR: Outcome.ERROR,
}


class RunSupervisor:
    def __init__(self, run_id: str, deps: Deps, adopted_from: RunState | None = None) -> None:
        self.run_id = run_id
        self.d = deps
        self.adopted_from = adopted_from
        self._session = None
        self._last_event: AgentEvent | None = None
        self._gate_feedback: str | None = None
        self._answer: str | None = None
        self._gate_summary: str = ""
        #: Files the gates themselves changed. Excluded from the final commit.
        self._gate_artifacts: set[str] = set()
        #: The ceiling for the *task* this run belongs to, and where to roll usage
        #: up to. Loaded once per session; None means no task-level ceiling.
        self._task_budget: Budget | None = None
        self._sprint_execution_id: str | None = None

    # -- plumbing ----------------------------------------------------------
    async def _to(self, run: Run, new_state: RunState, note: str = "") -> None:
        old = run.state
        run.state = fsm.transition(run.state, new_state)
        await self.d.store.update_run(run)
        await self.d.bus.publish(PlatformEvent(
            kind=EventKind.RUN_STATE, run_id=run.id, task_id=run.task_id,
            project_id=run.project_id,
            data={"from": old.value, "to": new_state.value, "note": note}))
        if run.worktree_path and new_state in (S.WAITING_QUOTA, S.WAITING_INPUT, S.PAUSED,
                                               S.FAILED, S.COMPLETED, S.CANCELLED):
            try:
                Ledger(run.worktree_path).append_progress(
                    f"state {old.value} -> {new_state.value} {note}".rstrip())
            except OSError:
                pass

    async def _refresh_desired(self, run: Run) -> Run:
        fresh = await self.d.store.get_run(run.id)
        if fresh is not None:
            run.desired_state = fresh.desired_state
            run.answer = fresh.answer
        return run

    async def _set_task_state(self, task, state: TaskState) -> None:
        task.state = state
        await self.d.store.update_task(task)
        await self.d.bus.publish(PlatformEvent(
            kind=EventKind.TASK_STATE, task_id=task.id, project_id=task.project_id,
            data={"state": state.value}))

    # -- main loop ---------------------------------------------------------
    async def run_loop(self) -> None:
        run = await self.d.store.get_run(self.run_id)
        if run is None:
            log.error("supervisor started for unknown run %s", self.run_id)
            return
        task = await self.d.store.get_task(run.task_id)
        project = await self.d.store.get_project(run.project_id)
        adapter = self.d.registry.get(run.agent)
        try:
            if run.state is S.ADOPTING:
                await self._handle_adopting(run)
            while run.state not in fsm.TERMINAL_STATES:
                run = await self._refresh_desired(run)
                if run.desired_state is DesiredState.CANCELLED:
                    await self._cancel(run, task)
                    break
                if run.state is S.QUEUED:
                    await self._to(run, S.PREPARING)
                elif run.state is S.PREPARING:
                    await self._handle_preparing(run, task, project)
                elif run.state is S.RUNNING:
                    await self._handle_running(run, task, project, adapter)
                elif run.state in (S.WAITING_QUOTA, S.WAITING_INPUT, S.WAITING_APPROVAL,
                                   S.PAUSED):
                    await self._handle_waiting(run, task, adapter)
                elif run.state is S.RESUMING:
                    await self._handle_resuming(run, task, project, adapter)
                elif run.state is S.FINALIZING:
                    await self._handle_finalizing(run, task, project)
                elif run.state is S.PUBLISHING:
                    await self._handle_publishing(run, task, project)
                else:  # pragma: no cover - defensive
                    log.error("run %s in unhandled state %s", run.id, run.state)
                    await self._to(run, S.FAILED, note="unhandled state")
        except asyncio.CancelledError:
            await self._graceful_shutdown(run)
            raise
        except Exception as exc:  # noqa: BLE001 - a supervisor bug must not kill the daemon
            log.exception("supervisor crashed for run %s", run.id)
            run.error = f"supervisor crash: {exc}"
            try:
                if fsm.can(run.state, S.FAILED):
                    await self._to(run, S.FAILED, note="supervisor crash")
                await self._set_task_state(task, TaskState.FAILED)
                await self.d.notifier.run_failed(run, task, run.error)
            except Exception:  # noqa: BLE001
                log.exception("failure handling failed for run %s", run.id)
        finally:
            await self._stop_session()

    # -- state handlers ----------------------------------------------------
    async def _handle_adopting(self, run: Run) -> None:
        prior = self.adopted_from or S.RESUMING
        if run.worktree_path and not await self.d.workspace.adopt_worktree(run.worktree_path):
            run.error = f"worktree lost at {run.worktree_path}; cannot adopt"
            await self._to(run, S.FAILED, note="adoption failed")
            return
        if prior in fsm.WAIT_STATES:
            await self._to(run, prior, note="adopted")
        else:
            await self._to(run, S.RESUMING, note=f"adopted from {prior.value}")

    async def _handle_preparing(self, run: Run, task, project) -> None:
        # A Run belonging to a Task execution is handed its worktree by the Task
        # coordinator (ADR-0003) — many Runs share one branch. A standalone v0.1 run
        # still creates its own.
        if not run.worktree_path:
            if run.task_execution_id:
                raise RuntimeError(
                    f"run {run.id} belongs to task execution {run.task_execution_id} "
                    f"but was dispatched without a worktree — the coordinator must "
                    f"call TaskWorkspace.ensure() before starting the run")
            await self.d.workspace.validate_project(project.path)
            # A task may declare where its branch starts. The default is HEAD, which
            # is what v0.1 always did; naming a previous run's branch lets a follow-up
            # build on it instead of re-deriving those changes.
            base = task.base_ref or "HEAD"
            if task.base_ref:
                await self._verify_base(project, task.base_ref)
            run.worktree_path, run.branch = await self.d.workspace.ensure_worktree(
                project.path, run.id, f"shellmate/{run.id}", base=base)
            await self.d.store.update_run(run)
        # A worktree cut from a branch that has LEDGER.md committed inherits it.
        # Left alone, the agent reads a finished ledger for somebody else's task and
        # concludes there is nothing to do — so a foreign ledger is set aside here
        # rather than trusted.
        displaced = Ledger(run.worktree_path).write_initial(task, project, run)
        if displaced:
            log.warning("run %s: %s", run.id, displaced)
            await self.d.bus.publish(PlatformEvent(
                kind=EventKind.RUN_STATE, run_id=run.id, task_id=task.id,
                project_id=project.id,
                data={"note": displaced, "state": run.state.value}))
        await self._to(run, S.RUNNING, note="prepared")
        await self.d.notifier.run_started(run, task)

    async def _verify_base(self, project, base_ref: str) -> None:
        """Fail early and clearly if the base is gone.

        Without this, `git worktree add` fails with a message about an unknown
        revision, three layers down, and the run just says "PREPARING failed". A
        branch someone archived last week is the likely cause and is worth naming.
        """
        from shellmate.services.workspace import GitError, run_git
        try:
            await run_git("rev-parse", "--verify", f"{base_ref}^{{commit}}",
                          cwd=project.path)
        except GitError as exc:
            raise GitError(
                f"base ref '{base_ref}' does not exist in {project.path} — it may "
                f"have been merged and deleted, or archived. Submit the task without "
                f"--base to start from HEAD.") from exc

    async def _handle_running(self, run: Run, task, project, adapter) -> None:
        if self._session is None:
            first_stretch = (await self.d.store.latest_checkpoint(run.id)) is None
            if first_stretch and not self._gate_feedback:
                instructions = (task.prompt +
                                "\n\nMaintain .shellmate/LEDGER.md as instructed.")
                resume_sid = None
            else:
                instructions, resume_sid = await self.d.checkpointer.resume_context(
                    run, task, project, answer=self._answer,
                    gate_feedback=self._gate_feedback)
            self._answer = None
            self._gate_feedback = None
            await self._start_session(run, task, project, adapter, instructions, resume_sid)

        outcome = await self._consume_stretch(run, adapter)
        ev = self._last_event

        if outcome is Outcome.INTERRUPTED:
            return  # desired-state handling at loop top does the rest
        if outcome is Outcome.DONE:
            await self._to(run, S.FINALIZING, note="agent done")
        elif outcome is Outcome.LIMIT:
            run.resume_at = await self.d.quota.observe_limit(ev, run)
            await self.d.checkpointer.checkpoint(run, "quota")
            await self._to(run, S.WAITING_QUOTA,
                           note=f"resume_at={run.resume_at.isoformat()}")
            summary = await self._safe_diff(run)
            await self.d.notifier.run_waiting_quota(run, task, run.resume_at, summary)
        elif outcome is Outcome.QUESTION:
            run.pending_question = str(ev.data.get("prompt", ""))[:1000]
            await self.d.checkpointer.checkpoint(run, "question")
            await self._to(run, S.WAITING_INPUT, note="agent asked a question")
            await self.d.notifier.run_question(run, task, run.pending_question)
        else:  # ERROR / ENDED
            message, error_class = "", None
            if outcome is Outcome.ERROR and ev is not None:
                error_class = ev.data.get("error_class", "error")
                message = f"{error_class}: {ev.data.get('message', '')}"
            elif outcome is Outcome.ENDED:
                message = "session ended without a result"
            remedy = remedy_for(error_class)
            if remedy:
                message = f"{message}\n→ {remedy}"
            run.error = message[:500]
            await self.d.checkpointer.checkpoint(run, "error")
            non_retryable = is_fatal(error_class)
            if not non_retryable and should_retry(run):
                run.attempt += 1
                await self._to(run, S.FAILED, note=f"attempt failed: {message}")
                await self._to(run, S.QUEUED, note=f"retry attempt {run.attempt}")
            else:
                await self._to(run, S.FAILED, note=message)
                await self._set_task_state(task, TaskState.FAILED)
                await self.d.notifier.run_failed(run, task, message)
        await self._stop_session()

    async def _handle_waiting(self, run: Run, task, adapter) -> None:
        cfg = self.d.cfg
        if run.desired_state is DesiredState.PAUSED and run.state is not S.PAUSED:
            await self._to(run, S.PAUSED, note="paused by human")
            return
        if run.state is S.PAUSED:
            if run.desired_state is DesiredState.ACTIVE:
                await self._to(run, S.RESUMING, note="unpaused")
            else:
                await asyncio.sleep(cfg.poll_interval_s)
            return
        if run.state is S.WAITING_APPROVAL:
            if run.approval == "granted":
                await self._to(run, S.PUBLISHING, note="approved by human")
            elif run.approval == "denied":
                # Not a failure. The branch is exactly what the operator would have
                # had anyway; they simply declined the push.
                note = run.approval_note or "publishing declined"
                summary = await self._safe_diff(run)
                await self._to(run, S.COMPLETED, note=f"not published: {note}")
                await self._set_task_state(task, TaskState.COMPLETED)
                await self.d.notifier.run_completed(
                    run, task, f"{summary} · not published ({note})")
            else:
                await asyncio.sleep(cfg.poll_interval_s)
            return
        if run.state is S.WAITING_INPUT:
            if run.answer:
                self._answer = run.answer
                run.answer = None
                run.pending_question = None
                await self._to(run, S.RESUMING, note="answer received")
            else:
                await asyncio.sleep(cfg.poll_interval_s)
            return
        # WAITING_QUOTA
        now = utcnow()
        if run.resume_at is None or now >= run.resume_at:
            if (AgentCapability.QUOTA_PROBE in adapter.capabilities
                    and not await adapter.probe()):
                run.resume_at = now + timedelta(seconds=cfg.probe_backoff_s)
                await self.d.store.update_run(run)
                return
            await self._to(run, S.RESUMING, note="quota window reopened")
            await self.d.notifier.run_resumed(run, task)
        else:
            remaining = (run.resume_at - now).total_seconds()
            await asyncio.sleep(min(cfg.poll_interval_s, max(remaining, 0.01)))

    async def _handle_resuming(self, run: Run, task, project, adapter) -> None:
        instructions, resume_sid = await self.d.checkpointer.resume_context(
            run, task, project, answer=self._answer, gate_feedback=self._gate_feedback)
        self._answer = None
        self._gate_feedback = None
        await self._start_session(run, task, project, adapter, instructions, resume_sid)
        await self._to(run, S.RUNNING, note="session live")

    async def _handle_finalizing(self, run: Run, task, project) -> None:
        # Snapshot before the gates run, so anything they generate can be told from
        # what the agent wrote and kept out of the commit.
        before = await self.d.workspace.dirty_paths(run.worktree_path)
        result = await run_gates(project.gates, cwd=run.worktree_path,
                                 timeout_s=self.d.cfg.gate_timeout_s)
        after = await self.d.workspace.dirty_paths(run.worktree_path)
        self._gate_artifacts = after - before
        await self.d.bus.publish(PlatformEvent(
            kind=EventKind.GATE_RESULT, run_id=run.id, task_id=task.id,
            data={"passed": result.passed, "feedback": result.feedback[:800]}))
        if result.environment_failure:
            # Nothing for an agent to fix. Feeding this back as "your code failed"
            # is how a missing toolchain turns into a wasted quota window.
            run.error = (f"the gate could not run: {result.command}\n"
                         f"{result.feedback[-400:]}")
            await self.d.checkpointer.checkpoint(run, "gate-environment")
            await self._to(run, S.FAILED, note="gate could not run (environment)")
            await self._set_task_state(task, TaskState.FAILED)
            await self.d.notifier.notify(Notification(
                kind="question", run_id=run.id, task_id=task.id,
                text=f"⚠ {task.title}\n"
                     f"the gate `{result.command}` could not run — this is the "
                     f"environment, not the code, so no agent can fix it.\n"
                     f"{result.feedback[-300:]}\n"
                     f"branch {run.branch} still has the work."))
            return

        if result.passed:
            await self.d.checkpointer.checkpoint(run, "final",
                                                 exclude=self._gate_artifacts)
            self._gate_summary = result.feedback[:200]
            # A Run belonging to a Task execution never publishes itself: one Task
            # is one branch and one pull request, and the Task coordinator decides
            # when that PR should exist. A Run publishing here would open a PR per
            # subtask and per review round.
            owned_by_task = bool(run.task_execution_id)
            publishable = (not owned_by_task and self.d.publisher is not None
                           and self.d.publisher.enabled_for(project))
            if publishable and project.require_approval and self.d.approvals is None:
                # Fail closed. A project that asked to be asked must never be
                # published because the daemon forgot to wire the approval service.
                log.error("project %s requires approval but no ApprovalService is "
                          "configured; not publishing", project.name)
                summary = await self._safe_diff(run)
                await self._to(run, S.COMPLETED,
                               note="not published: approval required but unavailable")
                await self._set_task_state(task, TaskState.COMPLETED)
                await self.d.notifier.run_completed(run, task, summary)
            elif publishable and self.d.approvals is not None and \
                    self.d.approvals.required_for(project):
                # The one irreversible step waits for a person; everything before it
                # already happened unattended.
                await self.d.approvals.request(run, task, project, self._gate_summary)
                await self._to(run, S.WAITING_APPROVAL, note="awaiting approval to publish")
            elif publishable:
                await self._to(run, S.PUBLISHING, note="gates passed; publishing")
            else:
                summary = await self._safe_diff(run)
                # Run first, then the task rollup: a crash between the two must never
                # leave a COMPLETED task pointing at an unfinished run.
                await self._to(run, S.COMPLETED, note=result.feedback[:100])
                await self._set_task_state(task, TaskState.COMPLETED)
                await self.d.notifier.run_completed(run, task, summary)
        elif gates_may_retry(run):
            run.gate_retries += 1
            self._gate_feedback = result.feedback
            await self._to(run, S.RUNNING,
                           note=f"gates failed, feedback round {run.gate_retries}")
        else:
            run.error = f"gates failed after {run.gate_retries} feedback rounds"
            await self.d.checkpointer.checkpoint(run, "gates-exhausted")
            await self._to(run, S.FAILED, note=run.error)
            await self._set_task_state(task, TaskState.FAILED)
            await self.d.notifier.run_failed(run, task,
                                             run.error + "\n" + result.feedback[:400])

    async def _handle_publishing(self, run: Run, task, project) -> None:
        """Push the branch and open/update the PR. Idempotent; retries transients only."""
        run.publish_attempts += 1
        await self.d.store.update_run(run)
        try:
            result = await self.d.publisher.publish(
                run, task, project, gate_summary=self._gate_summary)
        except PublishError as exc:
            await self.d.bus.publish(PlatformEvent(
                kind=EventKind.PUBLISH_FAILED, run_id=run.id, task_id=task.id,
                project_id=project.id,
                data={"error_class": exc.error_class, "fatal": exc.fatal,
                      "message": str(exc)[:400], "attempt": run.publish_attempts}))
            exhausted = run.publish_attempts >= run.budget.max_publish_attempts
            if exc.fatal or exhausted:
                # The work is safe on the local branch — say so, so nobody panics.
                run.error = (f"publish failed ({exc.error_class}): {exc}"
                             f"\n→ the work is committed on local branch {run.branch}; "
                             f"push it yourself or fix the cause and re-run")[:500]
                await self._to(run, S.FAILED, note=f"publish {exc.error_class}")
                await self._set_task_state(task, TaskState.FAILED)
                await self.d.notifier.run_failed(run, task, run.error)
            else:
                log.warning("publish attempt %d failed for %s (%s); retrying",
                            run.publish_attempts, run.id, exc.error_class)
                await asyncio.sleep(min(30.0, 2.0 ** run.publish_attempts))
                await self._to(run, S.PUBLISHING, note=f"retry {run.publish_attempts}")
            return

        summary = await self._safe_diff(run)
        await self._to(run, S.COMPLETED, note=f"published: {result.detail}")
        await self._set_task_state(task, TaskState.COMPLETED)
        await self.d.notifier.run_published(run, task, summary, result.pr_url)

    # -- session mechanics -------------------------------------------------
    async def _start_session(self, run: Run, task, project, adapter,
                             instructions: str, resume_sid: str | None) -> None:
        # Everything the agent needs in place happens *here*, not in the callers.
        # There are two callers — _handle_running and _handle_resuming — and putting
        # this in one of them is precisely the bug that shipped three times: linking
        # at worktree creation missed the sprint path, hoisting it out of the
        # creation branch missed adoption, and guarding _handle_running missed
        # resume. One choke point, so a fourth entry cannot reintroduce it.
        self._ensure_toolchain(run, project)
        await self._load_task_budget(run)

        # A Scrum run carries a role, which decides its system prompt and permissions
        # (ADR-0004). A standalone v0.1 run keeps the original ledger discipline
        # prompt and the configured permission mode.
        if run.task_execution_id:
            policy = policy_for(run.role)
            system_append, permission_mode = policy.system_append, policy.permission_mode
        else:
            system_append, permission_mode = SYSTEM_APPEND, self.d.cfg.permission_mode
        ctx = StartContext(
            run=run, task=task, project=project, workdir=run.worktree_path,
            instructions=instructions, resume_session_id=resume_sid,
            extra={"system_append": system_append,
                   "permission_mode": permission_mode,
                   "role": run.role.value})
        self._session = await adapter.start(ctx)
        self._queue: asyncio.Queue = asyncio.Queue()
        self._pump = asyncio.create_task(self._pump_events())

    async def _pump_events(self) -> None:
        try:
            async for ev in self._session.events():
                await self._queue.put(ev)
        except Exception as exc:  # noqa: BLE001
            await self._queue.put(AgentEvent.error(
                "supervisor", None, error_class="stream_crash", message=str(exc)[:300]))
        finally:
            await self._queue.put(_END)

    async def _consume_stretch(self, run: Run, adapter) -> Outcome:
        cfg = self.d.cfg
        transcript = TranscriptWriter(self.d.transcripts_dir, run.id)
        outcome: Outcome | None = None
        last_ckpt = time.monotonic()
        while True:
            try:
                item = await asyncio.wait_for(self._queue.get(), cfg.event_wait_timeout_s)
            except asyncio.TimeoutError:
                run = await self._refresh_desired(run)
                if run.desired_state is not DesiredState.ACTIVE:
                    await self._stop_session()
                    return Outcome.INTERRUPTED
                if time.monotonic() - last_ckpt > cfg.periodic_checkpoint_s:
                    await self.d.checkpointer.checkpoint(run, "periodic")
                    last_ckpt = time.monotonic()
                continue
            if item is _END:
                break
            ev: AgentEvent = item
            transcript.append(ev)
            await self.d.bus.publish(PlatformEvent.from_agent_event(
                ev, run_id=run.id, task_id=run.task_id, project_id=run.project_id))

            if ev.type is AgentEventType.SESSION_STARTED:
                run.session_id = ev.session_id
                run.session_resumable = (bool(ev.data.get("resumable"))
                                         and AgentCapability.NATIVE_RESUME
                                         in adapter.capabilities)
                await self.d.store.update_run(run)
            elif ev.type is AgentEventType.USAGE:
                tokens_in = int(ev.data.get("tokens_in", 0))
                tokens_out = int(ev.data.get("tokens_out", 0))
                cost_usd = float(ev.data.get("cost_usd", 0.0))
                run.usage.add(tokens_in=tokens_in, tokens_out=tokens_out,
                              cost_usd=cost_usd)
                await self.d.store.update_run(run)
                # Two ceilings, checked in order of scope. The run ceiling stops one
                # session going strange; the task ceiling stops a task whose total
                # has crept past its allowance across several sessions — a review
                # loop is many Runs, and checking only this one would grant the full
                # allowance once per Run.
                violation = (budget_violation(run)
                             or await self._task_budget_violation(
                                 run, tokens_in, tokens_out, cost_usd))
                if violation:
                    self._last_event = AgentEvent.error(
                        ev.agent, ev.session_id, error_class="budget_exceeded",
                        message=violation)
                    await self._stop_session()
                    return Outcome.ERROR
            # First verdict wins. Agents commonly report the same ending twice
            # (a structured result, then a trailing transport error); letting the
            # later, vaguer one win would turn a quota pause into a hard failure.
            elif ev.type in _VERDICTS and outcome is None:
                outcome = _VERDICTS[ev.type]
                self._last_event = ev
        return outcome or Outcome.ENDED

    def _ensure_toolchain(self, run: Run, project) -> None:
        """Link the project's shared paths in, immediately before an agent starts.

        Deliberately *not* at worktree creation, which is where this lived and where
        it kept missing. There are three ways into RUNNING and creation is only one
        of them: a sprint Run is handed a worktree by the coordinator, an adopted
        Run goes ADOPTING -> RUNNING after a restart, and a resumed Run goes
        RESUMING -> RUNNING after a quota wall. Two of those skipped PREPARING
        entirely, so `--share node_modules` silently did nothing and every gate died
        with `command not found`.

        Starting a session is the one choke point all three pass through. It is also
        the moment the guarantee is actually needed — the toolchain has to exist
        because an agent is about to use it, not because a directory was created.
        Idempotent, and a few stat calls against a symlink that is usually there.
        """
        if not run.worktree_path or not getattr(project, "share_paths", None):
            return
        linked = self.d.workspace.share_into(project.path, run.worktree_path,
                                             project.share_paths)
        if linked:
            log.info("run %s: linked %s into the worktree", run.id, ", ".join(linked))
        # Sharing skips a source that is not there, which is right — but silently
        # right is wrong here. If the operator asked for node_modules and it does
        # not exist in the main checkout, every gate is about to die with
        # `command not found`, and the cause deserves to be visible now rather than
        # inferred from a gate failure twenty minutes later.
        missing = [p for p in project.share_paths
                   if not Path(run.worktree_path, p).exists()]
        if missing:
            log.warning(
                "run %s: asked to share %s, but they are not in %s — gates that need "
                "them will fail with 'command not found'. Install them in the main "
                "checkout first.",
                run.id, ", ".join(missing), project.path)

    async def _task_budget_violation(self, run: Run, tokens_in: int, tokens_out: int,
                                     cost_usd: float) -> str | None:
        """Roll this session's spend up to its task and sprint, then check the total.

        A v0.1 queue task has no TaskExecution, so there is nothing to roll up and
        the Run ceiling is the whole story — one Run is the whole task there.
        """
        if not run.task_execution_id:
            return None
        total = await self.d.store.add_usage(
            task_execution_id=run.task_execution_id,
            sprint_execution_id=self._sprint_execution_id,
            tokens_in=tokens_in, tokens_out=tokens_out, cost_usd=cost_usd)
        if total is None or self._task_budget is None:
            return None
        return task_budget_violation(self._task_budget, total)

    async def _load_task_budget(self, run: Run) -> None:
        """Cache the task's ceiling once per session rather than per usage event.

        The ceiling is set when the task starts and does not change under us; the
        *usage* is what moves, and that is read fresh on every check.
        """
        self._task_budget = None
        self._sprint_execution_id = None
        if not run.task_execution_id:
            return
        tx = await self.d.store.get_task_execution(run.task_execution_id)
        if tx is None:
            return
        self._sprint_execution_id = tx.sprint_execution_id
        if not tx.budget.is_unlimited():
            self._task_budget = tx.budget

    async def _stop_session(self) -> None:
        if self._session is not None:
            try:
                await self._session.stop()
            except Exception:  # noqa: BLE001
                log.exception("session stop failed")
            pump = getattr(self, "_pump", None)
            if pump is not None and not pump.done():
                try:
                    await asyncio.wait_for(pump, 5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pump.cancel()
            self._session = None

    async def _safe_diff(self, run: Run) -> str:
        if not run.worktree_path:
            return "no worktree"
        try:
            return await self.d.workspace.diff_summary(run.worktree_path)
        except Exception:  # noqa: BLE001
            return "diff unavailable"

    async def _cancel(self, run: Run, task) -> None:
        await self._stop_session()
        if run.worktree_path:
            try:
                await self.d.checkpointer.checkpoint(run, "cancel")
            except Exception:  # noqa: BLE001
                log.exception("cancel checkpoint failed")
        await self._set_task_state(task, TaskState.CANCELLED)
        await self._to(run, S.CANCELLED, note="desired_state=CANCELLED")
        await self.d.notifier.run_cancelled(run, task)

    async def _graceful_shutdown(self, run: Run) -> None:
        """Daemon stopping: save everything, leave state for adoption."""
        try:
            await self._stop_session()
            if run.state not in fsm.TERMINAL_STATES and run.worktree_path:
                await self.d.checkpointer.checkpoint(run, "shutdown")
        except Exception:  # noqa: BLE001
            log.exception("graceful shutdown incomplete for run %s", run.id)
