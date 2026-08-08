"""Sprint artifacts, computed from the event log (PLAN-v0.2 §7, Phase H).

This is the payoff for v0.1's append-only event design. Both artifacts are derived
from events plus the execution rows — nothing is accumulated in a counter along the
way, so a metric can never drift from what actually happened, and a metric that turns
out to be wrong can be recomputed from history rather than being lost.

The §1.5 guarantee lives here: **intervention rate is computable from events alone.**
`human.intervention.required` and `human.intervention.resolved` carry the reason code,
so "how often did this need me, and why" is a query, not an estimate. If a future
change stops emitting those two events, the number silently becomes a lie — hence the
test that computes it from a synthetic log with no execution rows at all.

These are *preparation material for human meetings*. ShellMate does not run the Demo
and does not run the Retro; suggesting process changes to a team it is not part of
would be exactly the overreach the Human Boundary exists to prevent. Everything in
the Retro's suggestions section is therefore marked as a suggestion, in those words.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field

from shellmate.core import fsm
from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import (
    EscalationReason,
    SprintExecution,
    TaskExecution,
    TaskExecutionState,
)
from shellmate.core.ports import StateStore
from shellmate.services.escalation import HUMAN_READABLE

log = logging.getLogger(__name__)

T = TaskExecutionState


@dataclass
class SprintMetrics:
    """Everything the two artifacts quote. Derived, never accumulated."""

    tasks_total: int = 0
    tasks_done: int = 0
    tasks_incomplete: int = 0
    tasks_escalated: int = 0
    tasks_zero_intervention: int = 0
    interventions: int = 0
    intervention_reasons: Counter = field(default_factory=Counter)
    review_iterations: Counter = field(default_factory=Counter)
    approvals_by_iteration: Counter = field(default_factory=Counter)
    runs_failed: int = 0
    quota_interruptions: int = 0
    cost_usd: float = 0.0
    tokens: int = 0

    @property
    def zero_intervention_share(self) -> float:
        """The number that matters (§1.5): what fraction ran without needing a person.

        Reported as a share of *all* tasks, not of completed ones. Measuring against
        completions would let a sprint that escalated everything and finished little
        report a flattering number.
        """
        return self.tasks_zero_intervention / self.tasks_total if self.tasks_total else 0.0

    @property
    def first_pass_approval_share(self) -> float:
        total = sum(self.approvals_by_iteration.values())
        return self.approvals_by_iteration.get(1, 0) / total if total else 0.0


def compute_metrics(events: list[PlatformEvent],
                    executions: list[TaskExecution] | None = None) -> SprintMetrics:
    """Derive the sprint's numbers.

    ``executions`` is optional on purpose: the intervention metrics must be
    computable from events alone, and the test suite proves it by passing none.
    """
    executions = executions or []
    m = SprintMetrics()

    intervened: set[str] = set()
    for ev in events:
        if ev.kind == EventKind.HUMAN_INTERVENTION_REQUIRED:
            m.interventions += 1
            reason = ev.data.get("reason") or ""
            if reason:
                m.intervention_reasons[reason] += 1
            tx_id = ev.data.get("task_execution_id")
            if tx_id:
                intervened.add(str(tx_id))
        elif ev.kind == EventKind.REVIEW_COMPLETED:
            iteration = int(ev.data.get("iteration") or 0)
            if iteration:
                m.review_iterations[iteration] += 1
                if str(ev.data.get("verdict")) == "approved":
                    m.approvals_by_iteration[iteration] += 1
        elif ev.kind == EventKind.QUOTA_OBSERVED:
            m.quota_interruptions += 1
        elif ev.kind == EventKind.RUN_STATE and ev.data.get("to") == "FAILED":
            m.runs_failed += 1

    seen_tasks = {str(ev.data.get("task_execution_id"))
                  for ev in events
                  if ev.kind == EventKind.TASK_DISCOVERED and ev.data.get("task_execution_id")}

    if executions:
        m.tasks_total = len(executions)
        m.tasks_done = sum(1 for tx in executions if tx.state is T.DONE)
        m.tasks_incomplete = m.tasks_total - m.tasks_done
        m.tasks_escalated = len(intervened)
        m.tasks_zero_intervention = sum(1 for tx in executions if tx.id not in intervened)
        for tx in executions:
            m.cost_usd += tx.usage.cost_usd
            m.tokens += tx.usage.tokens_in + tx.usage.tokens_out
    else:
        # Events-only mode. Less rich, but the §1.5 numbers still come out.
        m.tasks_total = len(seen_tasks)
        m.tasks_escalated = len(intervened)
        m.tasks_zero_intervention = len(seen_tasks - intervened)
    return m


# ── rendering ───────────────────────────────────────────────────────────────
def demo_brief(sx: SprintExecution, executions: list[TaskExecution],
               metrics: SprintMetrics) -> str:
    """What to show, in the order to show it, with the links to open."""
    done = [tx for tx in executions if tx.state is T.DONE]
    incomplete = [tx for tx in executions if tx.state is not T.DONE]

    lines = [f"# Demo Brief — {sx.sprint_name or sx.external_sprint_id}", ""]
    if sx.sprint_goal:
        lines += [f"**Sprint goal:** {sx.sprint_goal}", ""]
    lines += [f"{metrics.tasks_done} of {metrics.tasks_total} tasks completed.", ""]

    lines += ["## Suggested demo sequence", ""]
    if done:
        # Tracker priority order: the human decided what mattered most, so that is
        # the order the demo should follow.
        for i, tx in enumerate(sorted(done, key=lambda t: (t.priority, t.external_task_id)), 1):
            lines.append(f"{i}. **{tx.title or tx.external_task_id}** "
                         f"([{tx.external_task_id}]({tx.external_url or '#'}))")
            if tx.pr_url:
                lines.append(f"   - PR: {tx.pr_url}")
            if tx.branch:
                lines.append(f"   - branch: `{tx.branch}`")
    else:
        lines.append("_Nothing completed this sprint._")

    lines += ["", "## Not completed", ""]
    if incomplete:
        for tx in sorted(incomplete, key=lambda t: (t.priority, t.external_task_id)):
            why = _why_incomplete(tx)
            lines.append(f"- **{tx.title or tx.external_task_id}** — {why}")
    else:
        lines.append("_Everything in the sprint was completed._")

    lines += ["", "## Known limitations", ""]
    limits = [f"- {tx.title or tx.external_task_id}: {tx.escalation_detail}"
              for tx in executions if tx.state is T.NEEDS_HUMAN and tx.escalation_detail]
    lines += limits or ["- None recorded."]

    lines += ["", "## Numbers", "",
              f"- Tasks completed: {metrics.tasks_done} / {metrics.tasks_total}",
              f"- Needed a human: {metrics.interventions} time(s) "
              f"across {metrics.tasks_escalated} task(s)",
              f"- Ran start to finish without you: "
              f"{metrics.tasks_zero_intervention} "
              f"({metrics.zero_intervention_share:.0%})"]
    if metrics.tokens:
        lines.append(f"- Tokens: {metrics.tokens:,}"
                     + (f" (≈${metrics.cost_usd:.2f} at API rates; on a subscription "
                        f"this is quota, not billing)" if metrics.cost_usd else ""))
    return "\n".join(lines) + "\n"


def retro_draft(sx: SprintExecution, executions: list[TaskExecution],
                metrics: SprintMetrics) -> str:
    """Material for the team's retro — observations and questions, not verdicts."""
    lines = [f"# Retrospective Draft — {sx.sprint_name or sx.external_sprint_id}", "",
             "_Generated from the event log. These are observations for your retro, "
             "not conclusions — ShellMate was not in the room._", ""]

    lines += ["## Outcome", "",
              f"- Completed: {metrics.tasks_done} / {metrics.tasks_total}",
              f"- Incomplete: {metrics.tasks_incomplete}",
              f"- Failed runs: {metrics.runs_failed}",
              f"- Quota interruptions: {metrics.quota_interruptions}", ""]

    lines += ["## Where it needed you", "",
              f"ShellMate stopped for a human **{metrics.interventions} time(s)** "
              f"across {metrics.tasks_escalated} task(s). "
              f"**{metrics.zero_intervention_share:.0%}** of tasks ran start to finish "
              f"without you.", ""]
    if metrics.intervention_reasons:
        lines.append("| Reason | Count |")
        lines.append("|---|---|")
        for reason, count in metrics.intervention_reasons.most_common():
            lines.append(f"| {_readable(reason)} | {count} |")
        lines.append("")
        top, count = metrics.intervention_reasons.most_common(1)[0]
        lines += [f"The most common reason was _{_readable(top)}_ ({count}). "
                  + _suggestion_for(top), ""]
    else:
        lines += ["No interventions were needed.", ""]

    lines += ["## Review loop", ""]
    if metrics.review_iterations:
        lines.append("| Iteration | Reviews | Approved |")
        lines.append("|---|---|---|")
        for iteration in sorted(metrics.review_iterations):
            lines.append(f"| {iteration} | {metrics.review_iterations[iteration]} | "
                         f"{metrics.approvals_by_iteration.get(iteration, 0)} |")
        lines += ["",
                  f"First-pass approval rate: {metrics.first_pass_approval_share:.0%}.", ""]
    else:
        lines += ["No review cycles recorded.", ""]

    stuck = [tx for tx in executions
             if tx.state in (T.NEEDS_HUMAN, T.BLOCKED)]
    lines += ["## Still stuck", ""]
    lines += ([f"- **{tx.title or tx.external_task_id}** — "
               f"{_readable(tx.escalation_reason.value) if tx.escalation_reason else 'blocked'}"
               f": {tx.escalation_detail[:160]}" for tx in stuck]
              or ["Nothing is waiting on a human."])

    lines += ["", "## Suggestions (from the data, for you to judge)", ""]
    lines += _suggestions(metrics) or ["- Nothing stands out."]
    return "\n".join(lines) + "\n"


def _readable(reason: str) -> str:
    try:
        return HUMAN_READABLE[EscalationReason(reason)]
    except (ValueError, KeyError):
        return reason or "unknown"


def _why_incomplete(tx: TaskExecution) -> str:
    if tx.state is T.NEEDS_HUMAN and tx.escalation_reason:
        return f"waiting on you — {_readable(tx.escalation_reason.value)}"
    if tx.state in fsm.TASK_WORKING_STATES:
        return f"still in progress ({tx.state.value})"
    if tx.state is T.AWAITING_MERGE:
        return "ready to merge — that button is yours"
    if tx.state is T.CANCELLED:
        return "cancelled"
    return tx.state.value


_SUGGESTION_BY_REASON = {
    EscalationReason.AMBIGUOUS_REQUIREMENT.value:
        "Acceptance criteria may be the cheapest thing to improve before the next sprint.",
    EscalationReason.REVIEW_ITERATIONS_EXHAUSTED.value:
        "Tasks that never converge are often too large; consider splitting them at planning.",
    EscalationReason.NEEDS_HUMAN_TO_HUMAN.value:
        "This is the boundary working as intended — no change needed unless the volume hurts.",
    EscalationReason.MERGE_AUTHORITY.value:
        "Expected: merging is deliberately yours. Only revisit if the queue is slowing you down.",
    EscalationReason.UNRECOVERABLE_ERROR.value:
        "Worth reading the failed runs — repeated errors are usually environmental, not agentic.",
}


def _suggestion_for(reason: str) -> str:
    return _SUGGESTION_BY_REASON.get(reason, "")


def _suggestions(m: SprintMetrics) -> list[str]:
    out: list[str] = []
    if m.tasks_total and m.zero_intervention_share < 0.5:
        out.append(f"- Over half the tasks needed you ({m.zero_intervention_share:.0%} "
                   "ran clean). Look at the reason table above before adding more "
                   "automation — the fix is usually in planning, not in the tooling.")
    if m.first_pass_approval_share and m.first_pass_approval_share < 0.5:
        out.append(f"- Only {m.first_pass_approval_share:.0%} of reviews approved on the "
                   "first pass. Either the acceptance criteria or the reviewer prompt is "
                   "carrying less information than the work needs.")
    if m.quota_interruptions > 3:
        out.append(f"- {m.quota_interruptions} quota interruptions. Sprint throughput is "
                   "bounded by the window, not by the agent — consider fewer parallel "
                   "tasks rather than more.")
    if m.runs_failed > m.tasks_total:
        out.append("- More failed runs than tasks. That pattern is usually one broken "
                   "environment repeating, not many independent problems.")
    return out


# ── writing ─────────────────────────────────────────────────────────────────
async def build(store: StateStore, sx: SprintExecution) -> tuple[str, str]:
    """Read everything and render both artifacts."""
    executions = await store.list_task_executions(sx.id)
    events = await store.tail_events(5000, project_id=sx.project_id)
    metrics = compute_metrics(events, executions)
    return demo_brief(sx, executions, metrics), retro_draft(sx, executions, metrics)


async def write(store: StateStore, sx: SprintExecution, out_dir: str) -> list[str]:
    """Render and save both artifacts. Returns the paths written.

    They go to ShellMate's data directory, **not into the user's repository**. A
    sprint report is ShellMate's output about its own work; committing it into
    someone's project would violate the zero-footprint rule that made v0.1 usable on
    a repo written in any language. A human who wants them in the repo can copy them.
    """
    demo, retro = await build(store, sx)
    return _save(out_dir, sx.sprint_name or sx.external_sprint_id, demo, retro)


def _save(out_dir: str, sprint_name: str, demo: str, retro: str) -> list[str]:
    """Sync half — the file I/O, kept out of the coroutine."""
    from pathlib import Path

    target = Path(out_dir).expanduser() / "sprints" / _slug(sprint_name)
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in (("DEMO.md", demo), ("RETRO.md", retro)):
        path = target / name
        path.write_text(text, encoding="utf-8")
        written.append(str(path))
    log.info("sprint artifacts written to %s", target)
    return written


def _slug(text: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "sprint"
