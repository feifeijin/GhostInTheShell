"""Closing the loop on a standalone run: red CI becomes a follow-up task.

v0.2 gave Scrum Tasks a PR feedback loop. A plain v0.1 run — `shellmate task submit`,
gates pass, PR opens — had nowhere for CI to report back to. The branch went red and
sat there until a human noticed, which is the exact shape of problem ShellMate exists
to remove.

**The fix is not a new pipeline.** A red build produces a *new task*, on the same
branch, with the failure as its goal. Everything downstream — dispatch, worktree,
quota waiting, gates, publishing, the update to the same PR — already works, and
building a parallel "CI fix" path would have meant re-earning all of it.

```
run COMPLETED, PR open ──poll──▶ CI red ──▶ task(base=run.branch, goal=the failure)
                                    │                       │
                                    └── green ──▶ done ──────┴──▶ normal pipeline
```

Three bounds, because an unattended loop that spends quota needs them:

* **Attempts.** A build red for a reason no agent can fix — a broken runner, a
  missing secret, a flaky integration test — must not queue a fix every poll,
  forever, at one quota window each.
* **Novelty.** The same failing checks twice in a row means the last fix did not
  work; trying again with the same information will not help either.
* **Opt-in.** Off unless the project asked for it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import Project, Run, RunState, Task
from shellmate.core.ports import Notification, StateStore, VcsProvider
from shellmate.services.bus import EventBus
from shellmate.services.notify import Notifier

log = logging.getLogger(__name__)

MAX_CI_FIX_ATTEMPTS = 2


@dataclass
class CiOutcome:
    action: str          # "green" | "fix" | "wait" | "exhausted" | "skip"
    detail: str = ""
    task_id: str = ""


class CiWatcher:
    """Polls published standalone runs and turns red builds into follow-up tasks."""

    def __init__(self, store: StateStore, bus: EventBus,
                 vcs: VcsProvider | None = None,
                 notifier: Notifier | None = None,
                 max_attempts: int = MAX_CI_FIX_ATTEMPTS) -> None:
        self.store = store
        self.bus = bus
        self.vcs = vcs
        self.notifier = notifier
        self.max_attempts = max_attempts

    async def watched(self) -> list[Run]:
        """Runs whose CI is worth asking about.

        Scrum runs are excluded: their Task coordinator already owns the PR loop,
        and two systems polling one pull request would fight over it.
        """
        runs = await self.store.list_runs(states=[RunState.COMPLETED])
        return [r for r in runs
                if r.pr_url and r.published_branch and not r.task_execution_id]

    async def tick(self) -> list[CiOutcome]:
        if self.vcs is None:
            return []
        outcomes = []
        for run in await self.watched():
            project = await self.store.get_project(run.project_id)
            if project is None or not project.ci_watch:
                continue
            try:
                outcomes.append(await self.check(run, project))
            except Exception:  # noqa: BLE001 - one bad PR must not stop the sweep
                log.exception("ci check failed for run %s", run.id)
        return outcomes

    async def check(self, run: Run, project: Project) -> CiOutcome:
        state = await self.vcs.pr_state(project.path, run.published_branch)

        if state.state == "merged" or not state.exists:
            return await self._stop_watching(run, "merged or closed")
        if state.checks_pending or not state.checks_total:
            # No checks at all means this repository has no CI; nothing to watch.
            return CiOutcome("wait", "checks still running"
                             if state.checks_pending else "no CI configured")
        if not state.ci_red:
            if run.ci_last_state != "green":
                run.ci_last_state = "green"
                await self.store.update_run(run)
                await self._announce(run, project, "✅ CI is green", state.checks_total)
            return CiOutcome("green", f"{state.checks_total} checks passed")

        signature = ",".join(sorted(state.checks_failing))
        if run.ci_last_state == signature:
            # Identical failures after a fix attempt: the fix did not work, and the
            # next attempt has no new information to work with.
            return CiOutcome("wait", "same failures as the last attempt")
        if run.ci_fix_attempts >= self.max_attempts:
            return await self._exhausted(run, project, state.checks_failing)

        return await self._queue_fix(run, project, state.checks_failing, signature)

    async def _queue_fix(self, run: Run, project: Project, failing: list[str],
                         signature: str) -> CiOutcome:
        task = Task(
            project_id=project.id,
            title=f"Fix CI: {', '.join(failing)[:50]}",
            prompt=_fix_prompt(run, failing),
            # Same branch: the fix must land on the PR that is red, not on a new one.
            base_ref=run.published_branch or run.branch or "",
            # Ahead of new work. A red build blocks a human who is waiting to merge.
            priority=10)
        await self.store.add_task(task)

        run.ci_fix_attempts += 1
        run.ci_last_state = signature
        await self.store.update_run(run)

        await self.bus.publish(PlatformEvent(
            kind=EventKind.TASK_CREATED, task_id=task.id, project_id=project.id,
            run_id=run.id,
            data={"title": task.title, "reason": "ci_red", "failing": failing,
                  "attempt": run.ci_fix_attempts}))
        await self._announce(
            run, project,
            f"🔴 CI failed ({', '.join(failing)}) — queued a fix "
            f"(attempt {run.ci_fix_attempts}/{self.max_attempts})", len(failing))
        return CiOutcome("fix", ", ".join(failing), task_id=task.id)

    async def _exhausted(self, run: Run, project: Project,
                         failing: list[str]) -> CiOutcome:
        detail = (f"CI still failing after {run.ci_fix_attempts} fix attempts: "
                  f"{', '.join(failing)}")
        run.ci_last_state = "exhausted"
        await self.store.update_run(run)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.HUMAN_INTERVENTION_REQUIRED, run_id=run.id,
            project_id=project.id,
            data={"reason": "unrecoverable_error", "detail": detail,
                  "pr_url": run.pr_url, "blocking": False}))
        await self._announce(run, project, f"⏸ {detail}\nthis one needs you", 0)
        return CiOutcome("exhausted", detail)

    async def _stop_watching(self, run: Run, why: str) -> CiOutcome:
        run.ci_last_state = "closed"
        await self.store.update_run(run)
        return CiOutcome("skip", why)

    async def _announce(self, run: Run, project: Project, text: str,
                        _count: int) -> None:
        if self.notifier is None:
            return
        await self.notifier.notify(Notification(
            kind="info", run_id=run.id, task_id=run.task_id,
            text=f"{text}\n{run.pr_url or run.published_branch}"))


def _fix_prompt(run: Run, failing: list[str]) -> str:
    """What the fixing agent is told.

    It is pointed at the *logs*, not given a guess about the cause: the failure
    names are all ShellMate knows, and inventing a diagnosis would send the agent
    down a path the evidence does not support.
    """
    checks = "\n".join(f"- {name}" for name in failing)
    return (
        "The pull request for this branch has a failing build.\n\n"
        f"## Failing checks\n\n{checks}\n\n"
        f"## Pull request\n\n{run.pr_url or '(no url recorded)'}\n\n"
        "Find out why these checks failed and fix them. Read the CI configuration "
        "in the repository and run the same commands locally — do not guess at the "
        "cause from the check names alone.\n\n"
        "Change only what is needed to make the build pass. If a check fails for a "
        "reason outside this repository (a missing secret, an unavailable service, "
        "an unrelated flaky test), say so in the ledger and stop rather than "
        "working around it.")
