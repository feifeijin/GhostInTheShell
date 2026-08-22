"""Domain models. Pure data — no I/O."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from uuid import uuid4

from pydantic import BaseModel, Field

from shellmate.core.events import utcnow


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:10]}"


class RunState(str, Enum):
    QUEUED = "QUEUED"
    PREPARING = "PREPARING"
    RUNNING = "RUNNING"
    WAITING_QUOTA = "WAITING_QUOTA"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    WAITING_INPUT = "WAITING_INPUT"
    PAUSED = "PAUSED"
    RESUMING = "RESUMING"
    FINALIZING = "FINALIZING"
    PUBLISHING = "PUBLISHING"
    ADOPTING = "ADOPTING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class DesiredState(str, Enum):
    """What the human/API wants. Supervisors reconcile toward this."""

    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    CANCELLED = "CANCELLED"


class AgentRole(str, Enum):
    """A role is prompt composition and policy, not a different adapter (ADR-0004).

    Defined here, beside the Run enums, because a Run carries its role.
    """

    DEVELOPER = "developer"
    REVIEWER = "reviewer"


class TaskState(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class Usage(BaseModel):
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0

    def add(self, tokens_in: int = 0, tokens_out: int = 0, cost_usd: float = 0.0) -> None:
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        self.cost_usd += cost_usd


class Budget(BaseModel):
    max_cost_usd: float | None = None
    max_tokens: int | None = None
    max_wall_seconds: int | None = None
    max_attempts: int = 2
    max_gate_retries: int = 2
    max_publish_attempts: int = 3  # transient network failures only; fatals don't retry

    def exceeded_by(self, usage: Usage, scope: str = "") -> str | None:
        """The ceiling this usage broke, phrased for a human, or None.

        ``scope`` names what was measured — "task", "run" — because the same
        Budget type guards several. A message that says only "tokens 812,000 >
        budget 800,000" leaves the operator asking *whose* tokens.
        """
        where = f"{scope} " if scope else ""
        if self.max_cost_usd is not None and usage.cost_usd > self.max_cost_usd:
            return (f"{where}cost {usage.cost_usd:.2f} USD > "
                    f"budget {self.max_cost_usd:.2f} USD")
        if self.max_tokens is not None and (usage.tokens_in + usage.tokens_out) > self.max_tokens:
            return (f"{where}tokens {usage.tokens_in + usage.tokens_out:,} > "
                    f"budget {self.max_tokens:,}")
        return None

    def is_unlimited(self) -> bool:
        return self.max_cost_usd is None and self.max_tokens is None


class MergePolicy(str, Enum):
    """Who is allowed to press Merge (PLAN-v0.2 §5.3).

    ``MANUAL`` is the default and stays the default. Merging is the one irreversible
    act in the pipeline — everything else ShellMate does lives on a branch a human can
    delete. Auto-merge is therefore opt-in per project, and refused outright in Team
    Mode: a repository shared with colleagues has social rules no CI signal encodes.
    """

    MANUAL = "manual"                     # always stop at AWAITING_MERGE
    AUTO_WHEN_GREEN = "auto_when_green"   # solo only: green CI, approved, no findings


class Project(BaseModel):
    id: str = Field(default_factory=lambda: new_id("proj"))
    name: str
    path: str
    default_agent: str = "claude-code"
    gates: list[str] = Field(default_factory=list)  # shell commands run in worktree at FINALIZING
    # Publishing is opt-in per project: without it ShellMate never touches a remote.
    publish: bool = False
    remote: str = "origin"
    base_branch: str | None = None  # None -> the repo's current default branch
    merge_policy: MergePolicy = MergePolicy.MANUAL
    merge_method: str = "squash"
    # Watch the PR's CI and queue a fix when it goes red. Off by default: it spends
    # quota without being asked, which is a thing to opt into deliberately.
    ci_watch: bool = False
    # Ask before pushing. The work still happens unattended; only the irreversible
    # step waits for a person.
    require_approval: bool = False
    # Paths symlinked from the main checkout into every worktree — typically
    # `node_modules`, `.venv`, `vendor`. A worktree does not inherit gitignored
    # files, so without this the toolchain is simply absent and no gate can run.
    share_paths: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)


class Task(BaseModel):
    id: str = Field(default_factory=lambda: new_id("task"))
    project_id: str
    title: str
    prompt: str
    agent: str | None = None  # None -> project default
    priority: int = 100  # lower dispatches first
    # Where this task's branch starts. Empty means the project's HEAD, which is the
    # v0.1 behaviour. A branch name here lets a follow-up task build on the previous
    # one instead of re-deriving its changes from scratch.
    base_ref: str = ""
    # Per-task ceilings, overriding the configured default. None means "use the
    # default"; the way to say *no* ceiling on one task is an explicit 0, which
    # `Budget` reads as unlimited only because nothing can cost less than zero.
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    state: TaskState = TaskState.PENDING
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Run(BaseModel):
    id: str = Field(default_factory=lambda: new_id("run"))
    task_id: str
    project_id: str
    agent: str
    state: RunState = RunState.QUEUED
    desired_state: DesiredState = DesiredState.ACTIVE
    attempt: int = 1
    session_id: str | None = None
    session_resumable: bool = False
    worktree_path: str | None = None
    branch: str | None = None
    resume_at: datetime | None = None
    pending_question: str | None = None
    answer: str | None = None
    published_branch: str | None = None  # human-readable slug pushed to the remote
    pr_url: str | None = None
    publish_attempts: int = 0
    # CI feedback for a standalone (non-Scrum) run. Bounded, because a build that is
    # red for a reason no agent can fix would otherwise queue a fix every poll.
    ci_fix_attempts: int = 0
    ci_last_state: str = ""
    # "" | "granted" | "denied". Its own field rather than reusing `answer`, because
    # "did the human say yes?" should not be a string comparison against prose.
    approval: str = ""
    approval_note: str = ""
    # v0.2: a Run's place in the Scrum hierarchy. All optional — a v0.1 standalone
    # run has none of them and behaves exactly as before.
    role: AgentRole = AgentRole.DEVELOPER
    task_execution_id: str | None = None
    external_subtask_id: str | None = None
    review_cycle_id: str | None = None
    usage: Usage = Field(default_factory=Usage)
    budget: Budget = Field(default_factory=Budget)
    gate_retries: int = 0
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Checkpoint(BaseModel):
    id: str = Field(default_factory=lambda: new_id("ckpt"))
    run_id: str
    ts: datetime = Field(default_factory=utcnow)
    git_ref: str | None = None
    session_id: str | None = None
    ledger: str = ""
    reason: str = ""


# ── v0.2 Scrum execution ────────────────────────────────────────────────────
# These record what ShellMate *did*, keyed by the tracker's identity for what to do.
# None of them is a Scrum entity: no Sprint, Task or Subtask is owned here (ADR-0011).


class OperatingMode(str, Enum):
    """Where the Human Boundary sits (PLAN-v0.2 §1.3)."""

    SOLO = "solo"    # no other humans involved; may post and (opt-in) auto-merge
    TEAM = "team"    # human-to-human interaction always escalates; drafts, never sends


class SprintExecutionState(str, Enum):
    """ShellMate's execution session over an external sprint — not the sprint's own
    status, which belongs to the tracker."""

    IDLE = "IDLE"
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    REPORTING = "REPORTING"
    CLOSED = "CLOSED"


class TaskExecutionState(str, Enum):
    DISCOVERED = "DISCOVERED"
    READY = "READY"
    IN_PROGRESS = "IN_PROGRESS"
    IN_REVIEW = "IN_REVIEW"
    REWORK = "REWORK"
    PUBLISHING = "PUBLISHING"
    IN_PR_REVIEW = "IN_PR_REVIEW"
    PR_REWORK = "PR_REWORK"
    AWAITING_MERGE = "AWAITING_MERGE"
    MERGING = "MERGING"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    DONE = "DONE"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"


class EscalationReason(str, Enum):
    """Why ShellMate stopped at the Human Boundary. Recorded on every escalation so
    the intervention rate (PLAN-v0.2 §1.5) is computable from events alone."""

    NEEDS_HUMAN_DECISION = "needs_human_decision"
    NEEDS_HUMAN_TO_HUMAN = "needs_human_to_human_communication"
    AMBIGUOUS_REQUIREMENT = "ambiguous_requirement"
    REVIEW_ITERATIONS_EXHAUSTED = "review_iterations_exhausted"
    PR_ITERATIONS_EXHAUSTED = "pr_iterations_exhausted"
    MERGE_AUTHORITY = "merge_authority"
    POLICY_BLOCK = "policy_block"
    UNRECOVERABLE_ERROR = "unrecoverable_error"


class ReviewKind(str, Enum):
    LOCAL = "local"   # AI reviewer, before push
    PR = "pr"         # human or bot feedback on the pull request


class ReviewVerdict(str, Enum):
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    ERROR = "error"   # missing/unparseable verdict — never treated as approval


class FindingSeverity(str, Enum):
    BLOCKING = "blocking"     # costs a review iteration, forces rework
    ADVISORY = "advisory"     # recorded and surfaced, costs nothing


class FindingSource(str, Enum):
    AI_REVIEW = "ai_review"
    HUMAN_REVIEW = "human_review"
    CI = "ci"
    GATE = "gate"


class SprintBudget(BaseModel):
    """Sprint-wide ceiling. Parallel tasks multiply quota burn (PLAN-v0.2 §6.3)."""

    max_cost_usd: float | None = None
    max_tokens: int | None = None

    def exceeded_by(self, usage: Usage) -> str | None:
        if self.max_cost_usd is not None and usage.cost_usd > self.max_cost_usd:
            return f"sprint cost {usage.cost_usd:.2f} USD > budget {self.max_cost_usd:.2f}"
        if self.max_tokens is not None and (usage.tokens_in + usage.tokens_out) > self.max_tokens:
            return f"sprint tokens {usage.tokens_in + usage.tokens_out} > budget {self.max_tokens}"
        return None


class SprintExecution(BaseModel):
    id: str = Field(default_factory=lambda: new_id("sx"))
    project_id: str
    provider: str                      # which ScrumProvider produced the sprint
    external_sprint_id: str
    sprint_name: str = ""
    sprint_goal: str = ""
    state: SprintExecutionState = SprintExecutionState.IDLE
    mode: OperatingMode = OperatingMode.SOLO
    max_concurrent_tasks: int = 2
    budget: SprintBudget = Field(default_factory=SprintBudget)
    usage: Usage = Field(default_factory=Usage)
    started_at: datetime | None = None
    closed_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class TaskExecution(BaseModel):
    id: str = Field(default_factory=lambda: new_id("tx"))
    sprint_execution_id: str
    project_id: str
    provider: str
    external_task_id: str
    external_url: str = ""
    title: str = ""                    # cached for notifications/reports only
    priority: int = 100                # cached from the last tick; provider is truth
    state: TaskExecutionState = TaskExecutionState.DISCOVERED
    branch: str | None = None
    worktree_path: str | None = None
    published_branch: str | None = None
    pr_url: str | None = None
    current_subtask_order: int | None = None
    completed_subtask_ids: list[str] = Field(default_factory=list)
    review_iterations: int = 0
    pr_review_iterations: int = 0
    escalation_reason: EscalationReason | None = None
    escalation_detail: str = ""
    escalation_draft: str = ""     # a reply for the human to edit and send; never sent
    human_note: str = ""           # what the human said when resolving; fed to the agent
    escalated_at: datetime | None = None
    resumed_at: datetime | None = None
    state_before_escalation: TaskExecutionState | None = None
    #: Everything every Run of this Task has spent — developer, reviewer, each
    #: retry, each resume after a quota wall. This is the number an operator means
    #: by "what did this task cost", and the one the task ceiling is checked against.
    usage: Usage = Field(default_factory=Usage)
    budget: Budget = Field(default_factory=Budget)
    #: A human said yes to pushing this Task, once. Persisted so the decision
    #: survives a restart: re-asking after every daemon bounce is how an approval
    #: prompt becomes noise, and a prompt people dismiss reflexively protects nothing.
    publish_approved: bool = False
    publish_attempts: int = 0
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ReviewCycle(BaseModel):
    id: str = Field(default_factory=lambda: new_id("rev"))
    task_execution_id: str
    iteration: int
    kind: ReviewKind = ReviewKind.LOCAL
    reviewer_run_id: str | None = None
    verdict: ReviewVerdict = ReviewVerdict.ERROR
    summary: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class Finding(BaseModel):
    id: str = Field(default_factory=lambda: new_id("find"))
    review_cycle_id: str
    severity: FindingSeverity = FindingSeverity.BLOCKING
    source: FindingSource = FindingSource.AI_REVIEW
    file: str = ""
    line: int | None = None
    message: str = ""
    resolved: bool = False
    created_at: datetime = Field(default_factory=utcnow)


class QuotaObservation(BaseModel):
    id: str = Field(default_factory=lambda: new_id("quota"))
    provider: str
    observed_at: datetime = Field(default_factory=utcnow)
    reset_at: datetime | None = None
    window: str = "unknown"
    note: str = ""
