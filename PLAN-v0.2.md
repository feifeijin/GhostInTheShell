# ShellMate v0.2 — Scrum Orchestration: Implementation Plan

**Status:** plan for review · **Revised:** 2026-08-02 (product-direction revision)
**Builds on:** [PLAN.md](PLAN.md) (v0.1, complete) · **Language:** Python ≥3.10, asyncio
**Method unchanged:** small tasks, phase by phase, tests at every phase boundary, one git commit per phase.

> **Revision note.** The phases, FSMs, reviewer design, VCS abstraction, tests and risk
> analysis from the first draft are preserved. Two things changed materially, both forced
> by product decisions: (a) ShellMate is **never the system of record** for Scrum entities —
> §2 and Phase A are redesigned around a `ScrumProvider` port; (b) the **Human Boundary**
> becomes a first-class architectural concept — new §1, extended escalation handling in the
> Task FSM, and a new Phase K for Azure DevOps validation.

---

## 0. The acceptance question

Everything below exists to make this answerable with *yes*:

> A human defines a Sprint and its Tasks and ordered Subtasks **in their own tracker**,
> presses Start, and walks away. Multiple AI agents execute Tasks concurrently, review each
> other's work, fix review findings, open PRs, respond to further review feedback, and the
> Sprint finishes with a complete audit, notification and documentation trail — pausing only
> at genuine human boundaries.

**v0.2 definition of done:** a Sprint containing ≥3 Tasks — one with ordered Subtasks, one
that fails review twice before passing, one that receives PR feedback after opening — runs
to completion unattended, produces merged-ready PRs, and generates a Demo Brief and
Retrospective Draft. Crossing a quota window mid-Sprint must not break it. Every human
intervention is recorded with a reason.

---

## 1. Product Operating Model / Human Boundary

This section governs everything below it. Where an implementation decision conflicts with
this section, this section wins.

### 1.1 What ShellMate is

ShellMate is an **execution and orchestration plane**. It is not an AI coding assistant, and
it is not a project-management system.

```
Existing enterprise tracker   =  System of Record   (Sprint, Task, priority, acceptance criteria)
ShellMate                     =  Execution / Orchestration Plane
Agent runtime (v0.1)          =  Engineering execution
```

Coding-agent intelligence is not the differentiation. The differentiation is orchestrating
agents inside real enterprise development workflows, and knowing exactly where to stop.

### 1.2 The Human Boundary

> **Human Boundary:** automate everything inside the engineering execution loop that does
> not require human judgment or human-to-human collaboration.

Inside the boundary — ShellMate automates:
writing and modifying code · running tests and gates · local AI code review · fixing review
findings · committing · pushing · opening and updating PRs · **reading** human review
comments · analysing them and implementing the technical fix · **drafting** a reply for the
human to send · tracking Sprint execution progress · preparing Demo and Retro material.

At the boundary — ShellMate stops and escalates:
a decision that belongs to a human · anything requiring human-to-human communication ·
accepting or rejecting a teammate's request · clarifying an ambiguous requirement with
another person · business or product judgment · authority to merge (default) · exhausted
review or fix iterations.

**ShellMate does not impersonate the developer.** It drafts; the human sends. Comments and
PRs are attributed to automation, and a reply to a colleague is proposed, never posted as
if it came from the person. This is a product commitment, not a configuration option.

### 1.3 The two operating modes

**Solo Mode — independent development.** The human owns the two ends: starting the work
(spec, plan, Sprint/Task definition, priorities, acceptance criteria) and final validation
(is the thing actually correct and complete). Everything between is as autonomous as
possible:

```
Spec → Plan → Sprint → Task execution → Development → AI review → Fix
     → Tests → PR → Merge → final human validation
```

*Long-term (not v0.2):* shrink even the final validation through automated verification,
visual validation, and eventually controlled A/B testing.

**Team Mode — human collaboration boundaries.** The same engineering automation, but every
interaction with *another human* stops at the boundary. ShellMate reads a reviewer's
comment, implements the technical fix, and drafts a response — then waits for the human to
decide whether to accept the request, push back, or ask a clarifying question. After the
human acts, ShellMate resumes.

The mode is a per-project setting; it changes escalation policy, not the execution engine.

| | Solo Mode | Team Mode |
|---|---|---|
| Local AI review loop | automatic | automatic |
| Technical fix from PR feedback | automatic | automatic |
| Replying to a human reviewer | may post | **drafts only — human sends** |
| Ambiguous requirement | escalate to the owner | escalate; never guess |
| Merge | opt-in auto-merge | manual (default), never auto |

### 1.4 Escalation is a first-class concept

Stopping correctly is a feature, so it needs structure. Every escalation records a
**reason code**:

`needs_human_decision` · `needs_human_to_human_communication` · `ambiguous_requirement` ·
`review_iterations_exhausted` · `pr_iterations_exhausted` · `merge_authority` ·
`policy_block` · `unrecoverable_error`

Each is an event (`human.intervention.required` → `human.intervention.resolved`), which is
what makes §1.5 measurable later.

### 1.5 The real benchmark

The benchmark is **not** lines of code written. It is:

> How much human intervention did a real Sprint require?

Future KPI: **Human Intervention Rate = human interventions / total executable workflow
units.**

v0.2 does **not** build a metrics system. It only guarantees the event log and Retro
artifact retain enough to compute these later: intervention count and reason, engineering
execution time, review iterations, PR rework iterations, quota consumption and wait time,
blocked/escalated tasks, and the share of work completed without intervention.

### 1.6 Why Scrum, and only Scrum, in v0.2

Scrum is the first management model supported because it is common, well-defined, and gives
a real environment to test in — not because ShellMate is committed to Scrum forever. Scrum
is the initial product boundary, not the final methodology.

---

## 2. Architecture: ShellMate owns execution, never the work items

**Hard constraint.** ShellMate must never become the system of record for Scrum entities.
Sprint, Task, Subtask, priority, dependencies, acceptance criteria and business decisions
live in the external provider. ShellMate reads them through an adapter and orchestrates
their execution.

This forced a redesign of the first draft, which had `sprints` and `subtasks` tables. Those
are gone.

### 2.1 The split

```
EXTERNAL (system of record)          SHELLMATE (execution plane)
─────────────────────────────        ──────────────────────────────
Sprint, goal, dates          ──read──▶  SprintExecution   (session over an external sprint)
Task, priority, criteria     ──read──▶  TaskExecution     (FSM, branch, worktree, PR, iterations)
Subtask, order               ──read──▶  (drives execution order only)
                             ◀─status─  optional write-back: state, PR link, comment
```

ShellMate persists **execution records keyed by external identity**, never the work items
themselves. If the tracker is the truth about *what* to build, ShellMate is the truth about
*what happened when we tried*.

### 2.2 `ScrumProvider` port (new)

```
ScrumProvider
 ├── available()                                  → (bool, reason)
 ├── get_active_sprint(project_ref)               → SprintRef   (id, name, goal, dates, state)
 ├── list_tasks(sprint_ref)                       → [TaskRef]   (id, title, description,
 │                                                               acceptance_criteria, priority,
 │                                                               state, assignee, url)
 ├── list_subtasks(task_ref)                      → [SubtaskRef] (id, order, title, description)
 └── report_status(task_ref, status, note, links) → None        ← OPTIONAL, opt-in, execution
                                                                   status only — never authoring
```

`report_status` is the only write, it is opt-in per project, and it may only report
execution facts ("in progress", "PR opened: <url>", "blocked: awaiting decision"). It may
never create, rename, reprioritise, decompose or close a work item on its own authority.

**Read models are value objects, not entities.** `SprintRef`, `TaskRef`, `SubtaskRef` are
frozen dataclasses fetched per tick and cached briefly. They are never migrated, never
edited, and never the source of truth in ShellMate's database.

### 2.3 Providers in v0.2

| Provider | Purpose | Phase |
|---|---|---|
| `FileScrumProvider` | Solo Mode + all automated testing. Reads a human-authored `.shellmate/sprint.yaml` from the project repo. ShellMate **never writes it** — the file (version-controlled, human-edited) is the system of record. | A |
| `AzureDevOpsScrumProvider` | The first real-world validation environment: enterprise/private ADO where work items, repos, PRs and reviews already live. | K |
| `AzureDevOpsVcsProvider` | ADO Repos + PRs, alongside the existing GitHub provider. | K |

Deliberately **not** in v0.2: Jira, GitHub Projects, Linear, GitLab boards. One local
provider for development plus one real enterprise provider is the right amount of
generalization to prove the port without inventing requirements.

### 2.4 What ShellMate persists

**`SprintExecution`** — `id`, `project_id`, `provider`, `external_sprint_id`, `state`
(execution session state), `started_at`, `closed_at`, `max_concurrent_tasks`, `budget`,
`mode` (`solo` | `team`).

**`TaskExecution`** — `id`, `sprint_execution_id`, `provider`, `external_task_id`,
`external_url`, `state` (Task FSM), `branch`, `worktree_path`, `pr_url`,
`current_subtask_order`, `review_iterations`, `pr_review_iterations`,
`escalation_reason`, `escalated_at`, `resolved_at`.

**`ReviewCycle`** — `id`, `task_execution_id`, `iteration`, `kind` (`local` | `pr`),
`reviewer_run_id`, `verdict`, `summary`, `created_at`.

**`Finding`** — `id`, `review_cycle_id`, `severity` (`blocking` | `advisory`), `file`,
`line`, `message`, `source` (`ai_review` | `human_review` | `ci` | `gate`).

**`Run`** (v0.1, extended) — adds `role`, `task_execution_id`, `external_subtask_id`,
`review_cycle_id`. No new Run states.

Every one of these is execution bookkeeping. None is a Scrum entity.

### 2.5 Layering

```
        External tracker (system of record)
                  │  ScrumProvider (read; opt-in status write-back)
              Scrum Layer
                  │
          Sprint Orchestrator        ← NEW
                  │
          Task Coordinator           ← NEW (review/fix loops, PR loop, escalation)
                  │
            Run Scheduler            ← v0.1, modified: executes what the orchestrator dispatches
                  │
             Supervisor              ← v0.1, unchanged
                  │
            Agent Adapter            ← v0.1, unchanged (roles are prompt-level)
                  │
           Claude / Mock / …
```

### 2.6 Simplifying decisions (each an ADR)

- **Implicit single Subtask.** A Task with no Subtasks is treated as having exactly one
  implicit Subtask covering the whole Task. One shape everywhere.
- **A review is a Run.** Reviewer work reuses quota waiting, checkpoints, adoption and
  budgets for free.
- **Branch and worktree belong to the Task execution, not the Run.** All Subtasks, review
  fixes and PR fixes for one Task commit to one branch and produce one PR. *Largest change
  to existing code*, scheduled early (Phase B).
- **No AI task creation** — see §1.2. Enforced structurally: there is no ShellMate table to
  create a Task in.

---

## 3. State machines

### 3.1 Sprint execution FSM

ShellMate does **not** own sprint status — that is the tracker's. This models ShellMate's
*execution session* over an external sprint:

```
IDLE ──human starts──> ACTIVE ──all tasks terminal or sprint ends──> REPORTING ──> CLOSED
 ACTIVE ──human pause──> PAUSED ──resume──> ACTIVE
 ACTIVE ──human stop──> CLOSED
```

`REPORTING` exists so Demo/Retro generation is a real state with its own failure handling.

### 3.2 Task execution FSM (the heart of v0.2)

Unchanged from the first draft except that it is keyed to an external task id, and
escalation carries a reason code (§1.4).

```
DISCOVERED ──ready (priority, criteria present)──> READY
   READY ──orchestrator dispatches──> IN_PROGRESS            (developer Run)
   IN_PROGRESS ──subtasks remain──> IN_PROGRESS              (next ordered Subtask)
   IN_PROGRESS ──work done, gates pass──> IN_REVIEW          (reviewer Run)
   IN_REVIEW ──changes_requested, iterations left──> REWORK
   REWORK ──developer Run──> IN_REVIEW                       ← LOOP 1 (bounded)
   IN_REVIEW ──approved──> PUBLISHING
   IN_REVIEW ──iterations exhausted──> NEEDS_HUMAN(review_iterations_exhausted)
   PUBLISHING ──push + PR open──> IN_PR_REVIEW
   IN_PR_REVIEW ──technical change requested──> PR_REWORK
   PR_REWORK ──developer Run + push──> IN_PR_REVIEW           ← LOOP 2 (bounded)
   IN_PR_REVIEW ──needs a human reply/decision──> NEEDS_HUMAN(needs_human_to_human_communication)
   IN_PR_REVIEW ──approved──> AWAITING_MERGE | MERGING
   AWAITING_MERGE ──human merges──> DONE
   MERGING ──merged──> DONE                                   (auto-merge, opt-in, Solo Mode only)
   NEEDS_HUMAN ──human resolves──> (returns to the state it left)
   any ──unrecoverable──> BLOCKED
   any ──human──> CANCELLED
```

Both loops explicit, both bounded, both escalate rather than spin. `NEEDS_HUMAN` is a
**wait state**: like `WAITING_QUOTA` it must not hold a concurrency slot, and it is where
the Human Boundary is enforced in code.

### 3.3 Run FSM

**Unchanged.** That is the point of the layering: the reliability machinery does not know
Scrum exists.

---

## 4. Reviewer Agent design

*(unchanged from the first draft)*

**Structured verdict, not prose.** The reviewer writes `.shellmate/REVIEW.json` in the
worktree (excluded from commits, like all `.shellmate/` metadata):

```json
{
  "verdict": "changes_requested",
  "summary": "Caching added but the retry path bypasses it.",
  "findings": [
    {"severity": "blocking", "file": "src/scraper.ts", "line": 88,
     "message": "retry() calls fetchRaw() directly, skipping the cache"},
    {"severity": "advisory", "file": "src/cache.ts", "line": 12,
     "message": "consider extracting the TTL constant"}
  ]
}
```

Missing or unparseable → `verdict = error`, counted as a failed iteration. **Never fail
open.**

**Only blocking findings force rework.** Advisory findings are recorded, surfaced in the PR
body and the Retro, and cost no iteration — otherwise loops never converge on style nits.

**Rubber-stamping is a real risk.** Mitigations in strength order: objective gates that
cannot be talked around; a reviewer session with *no developer context* (diff + task goal +
acceptance criteria only); optional different `reviewer_model`; human PR review as final
approval. The Retro reports approval-rate-by-iteration, so a reviewer approving 100% first
time is visible rather than assumed away.

**Bounds:** `max_review_iterations` (default 3), `max_pr_review_iterations` (default 2), per
Task, plus the Sprint budget as a global ceiling.

---

## 5. VcsProvider

*(unchanged, with ADO added in Phase K)*

```
VcsProvider
 ├── available()                                   → (bool, reason)
 ├── push(branch, remote, force)
 ├── open_or_update_pr(head, base, title, body)    → PullRequest
 ├── pr_status(head)                               → state, checks, mergeable
 ├── pr_reviews(head)                              → [ReviewComment]   ← NEW
 └── merge(head, method)                           → MergeResult       ← NEW, opt-in
```

`GitHubProvider` exists (v0.1.5) and is extended. `AzureDevOpsVcsProvider` arrives in
Phase K. The core domain imports nothing provider-specific; the contract test suite enforces
it, exactly as with `AgentAdapter`.

**Ingesting PR feedback** is the piece with no v0.1 analogue: poll `pr_reviews`, convert
unresolved comments into `Finding`s with `source=human_review`, and classify them (§6.5)
before deciding between an automatic fix and an escalation.

---

## 6. Sprint Orchestrator

A reconciliation loop at Sprint level — the same pattern as the Supervisor, one layer up. It
never talks to agents; it decides what is ready and hands work to the existing Scheduler.

### 6.1 Each tick

1. Fetch the active Sprint and its Tasks **from the `ScrumProvider`** (not from a local table).
2. Reconcile: create a `TaskExecution` for any external Task lacking one; drop executions
   whose Task disappeared or left the sprint.
3. Compute ready Tasks: acceptance criteria present, provider state eligible, **human-defined
   priority order**. No dependency inference.
4. Respect Subtask `order` — one Subtask at a time per Task.
5. Dispatch up to `max_concurrent_tasks` and the project's run concurrency.
6. Advance Task FSMs from Run outcomes.
7. Poll PR state and reviews for Tasks in `IN_PR_REVIEW`.
8. Optionally `report_status` back to the tracker.
9. Update progress, emit events; when all Tasks are terminal → `REPORTING`.

### 6.2 The tracker can change under us

Because ShellMate is not the system of record, a human may reprioritise, edit or remove a
Task mid-Sprint. The orchestrator must treat provider state as authoritative on every tick:
re-read priority, and stop dispatching a Task that has been removed. A Task already
`IN_PROGRESS` when it disappears is **paused and escalated**, never silently killed — the
work exists on a branch and a human should decide.

### 6.3 Concurrency and quota — the sharpest new risk

Three parallel Tasks burn quota three times faster, and the wall then stalls the whole
Sprint at once. Mitigations: `max_concurrent_tasks` default **2**; a Sprint-level budget
that pauses dispatch rather than failing Tasks; quota-aware dispatch that will not *start* a
new Task when the window is nearly spent, because a half-done Task costs more than an
unstarted one.

### 6.4 Merge policy

`merge_policy = manual | auto_on_approval`, default **manual** → `AWAITING_MERGE`. Auto-merge
is opt-in, requires green CI and no unresolved blocking findings, and is **Solo Mode only** —
in Team Mode merge authority is a human boundary by definition.

### 6.5 Classifying PR feedback (Team Mode's core logic)

Each unresolved review comment is classified:

- **Technical and unambiguous** ("this leaks a handle", "missing null check") → automatic
  `PR_REWORK`, fix, push, and a drafted reply.
- **Requires a decision or a conversation** ("why did you choose this approach?", "please
  align with the auth team", "can you split this PR?") → `NEEDS_HUMAN` with reason
  `needs_human_to_human_communication`, with a **drafted** response the human can edit and
  send.
- **Ambiguous** → escalate. Guessing here is the failure mode that destroys trust.

In Solo Mode the same classifier runs, but the boundary moves — **narrowly**.

*Revised during Phase E implementation.* The original plan said the second category
collapses into the first in Solo Mode. Building it showed that is too broad: "why did you
choose this approach?" left on your own PR is still a question you wanted answered, not a
licence to silently refactor. What Solo Mode actually removes is the *third-party* problem,
not the *judgment* problem. So:

- **Ambiguous** comments collapse into technical in Solo Mode. Guessing costs nothing when
  the reviewer and the operator are the same person, and the PR is read before merging anyway.
- **Questions and scope decisions still escalate** in both modes. What differs is what
  ShellMate may do afterwards: in Solo Mode it may post its own replies and (with explicit
  opt-in) merge; in Team Mode it drafts and never sends.

Bot comments never trip the boundary in either mode. A linter that asks "why is this import
unused?" is tool output wearing a question mark, and treating it as a colleague would make
every CI run a stop-the-world event.

### 6.6 CI

CI status is read through `pr_status`. A red build produces `Finding`s exactly like a review
comment, so **one mechanism handles gates, AI review, human review and CI**.

---

## 7. Sprint artifacts

Generated **from the event log** — the payoff for v0.1's append-only design. They are
preparation material for human meetings; ShellMate does not run the Demo or the Retro.

**Demo Brief** (`docs/sprints/<sprint>/DEMO.md`): Sprint Goal; completed vs incomplete
Tasks with tracker links; per-Task change summary and PR link; suggested demo sequence in
Task order; known limitations (advisory findings, escalated Tasks); metrics.

**Retrospective Draft** (`docs/sprints/<sprint>/RETRO.md`): completed vs incomplete; blocked
and escalated Tasks **with reason codes**; failed Runs and retry counts; review-iteration
histogram and approval-rate-by-iteration; quota interruptions and total wait time;
**human intervention count, reasons, and share of Tasks completed with zero intervention**
(§1.5); bottleneck analysis; suggested process improvements, clearly marked as suggestions.

---

## 8. Component impact

| Component | Action | Note |
|---|---|---|
| `core/fsm.py` | **Extend** | Task-execution and Sprint-execution FSMs beside the Run FSM |
| `core/models.py` | **Extend** | `SprintExecution`, `TaskExecution`, `ReviewCycle`, `Finding`, `AgentRole`; Run fields. **No Sprint/Task/Subtask entities** |
| `core/ports.py` | **Extend** | `ScrumProvider` (new); `VcsProvider` widened; `ReviewVerdict`; escalation reasons |
| `adapters/scrum/file.py` | **NEW** | Solo Mode + test provider; reads human-authored YAML, never writes |
| `adapters/scrum/azure_devops.py` | **NEW (Phase K)** | Enterprise validation target |
| `adapters/vcs/github.py` | **Extend** | `pr_reviews`, `merge` |
| `adapters/vcs/azure_devops.py` | **NEW (Phase K)** | ADO Repos + PRs |
| `adapters/store/sqlite.py` | **Extend** | Migration `0003_execution.sql` — execution records keyed by external id |
| `services/workspace.py` | **Modify** | Worktree lifetime Run → TaskExecution (**highest-risk change**) |
| `services/supervisor.py` | **Modify** | Accept `role`; report outcome to the Task FSM; otherwise unchanged |
| `services/scheduler.py` | **Modify** | Stop pulling `PENDING` tasks globally; execute what the orchestrator dispatches |
| `services/publish.py` | **Modify** | Publish per TaskExecution; PR body includes review history |
| `services/orchestrator.py` | **NEW** | Sprint reconciliation over provider state |
| `services/task_coordinator.py` | **NEW** | Task FSM driver; both review loops; escalation |
| `services/review.py` | **NEW** | Verdict parsing, finding classification, iteration bounds |
| `services/feedback.py` | **NEW** | PR comment classification (§6.5) and reply drafting |
| `services/escalation.py` | **NEW** | Human Boundary: reason codes, notify, resume-after-resolution |
| `services/roles.py` | **NEW** | Role → system prompt, permission mode, output contract |
| `services/sprint_report.py` | **NEW** | Demo Brief + Retro Draft from the event log |
| `cli/`, `api/` | **Extend** | sprint-execution verbs, escalation inbox, resume |
| Everything else | **Unchanged** | bus, store core, checkpointer, ledger, quota, gates, notify, channels, agent adapters |

---

## 9. Phased plan

Each phase: small tasks, tests at the boundary, one commit. Phases B and D carry the
technical risk; Phase K carries the reality risk.

### Phase A — Provider port, execution store, FSMs *(redesigned)*
- [x] A1 `core/ports.py`: `ScrumProvider` protocol + `SprintRef`/`TaskRef`/`SubtaskRef` value objects
- [x] A2 `core/models.py`: `SprintExecution`, `TaskExecution`, `ReviewCycle`, `Finding`, `AgentRole`, escalation reasons; extend `Run`
- [x] A3 `core/fsm.py`: task-execution and sprint-execution transition tables and guards
- [x] A4 Migration `0003_execution.sql` — execution records keyed by `(provider, external_id)`; unique constraint prevents duplicate executions
- [x] A5 `adapters/scrum/file.py`: read `.shellmate/sprint.yaml`; validation errors are actionable; **write path does not exist**
- [x] A6 Event taxonomy: `sprint.*`, `task.*`, `review.*`, `pr.*`, `human.intervention.*` (additive only)
- [x] **Tests:** every legal/illegal task and sprint transition; execution records round-trip; implicit-single-Subtask normalisation; provider contract suite (file provider); a test asserting **no code path writes Scrum entities**; migration idempotency on a populated v0.1.5 database

### Phase B — Task-owned branch and worktree *(unchanged, highest technical risk)*
- [x] B1 Move worktree/branch creation from Supervisor(Run) to TaskExecution lifecycle
- [x] B2 Multiple sequential Runs share one Task worktree; adoption still works
- [x] B3 Branch naming from the external task: `agent/<sprint>/<task-id>-<slug>`
- [x] B4 Concurrency guard: one active Run per TaskExecution, N Tasks in parallel
- [x] **Tests:** three Runs on one Task produce one branch; two Tasks never share a worktree; kill mid-Task and adopt; the v0.1 single-task path still passes unchanged

### Phase C — Roles and the Developer agent *(unchanged)*
- [x] C1 `services/roles.py`: role → system prompt, permission mode, output contract
- [x] C2 Developer role executes one ordered Subtask at a time; ledger per TaskExecution
- [x] C3 Task FSM advances through Subtasks in provider-defined `order`
- [x] **Tests:** subtask order respected under shuffled provider responses; a Task with no Subtasks behaves exactly as v0.1; developer prompt carries acceptance criteria

### Phase D — Reviewer agent and bounded local review loop *(unchanged)*
- [x] D1 Reviewer role: fresh session, diff + goal + criteria, read-mostly permissions
- [x] D2 `.shellmate/REVIEW.json` contract; `services/review.py` parser; malformed → `error`, never approval
- [x] D3 Blocking vs advisory; only blocking triggers `REWORK`
- [x] D4 Iteration bounds → `NEEDS_HUMAN(review_iterations_exhausted)` + notification
- [x] D5 `MockAgent` review scenarios (approve / request changes / malformed / crash)
- [x] **Tests:** approve first time; two rework rounds then approve; exhaustion escalates and does not loop; malformed never approves; advisory-only costs no iteration

### Phase E — VcsProvider generalization and the PR loop *(unchanged)*
- [x] E1 Widen the port: `pr_reviews`, `merge`, richer `pr_status`
- [x] E2 GitHub adapter implements them; provider contract test suite
- [x] E3 Ingest PR comments and CI failures as `Finding`s → `PR_REWORK`
- [x] E4 `merge_policy`; default `manual` → `AWAITING_MERGE`
- [x] **Tests:** fake provider drives request-changes → fix → push → approve; CI-red becomes findings; auto-merge refuses on red CI or unresolved blocking findings; idempotent re-push updates one PR

### Phase F — Sprint Orchestrator *(modified: reads provider state)*
- [x] F1 `services/orchestrator.py` reconciliation tick over `ScrumProvider`
- [x] F2 Ready-task discovery honouring human priority; no dependency inference
- [x] F3 Concurrency + Sprint budget + quota-aware dispatch
- [x] F4 Task lifecycle advancement from Run outcomes
- [x] F5 Provider drift: reprioritised, edited or removed Tasks handled per §6.2
- [x] F6 Adoption: rebuild sprint execution state after daemon restart
- [x] F7 Optional `report_status` write-back (opt-in, execution facts only)
- [x] **Tests:** priority ordering; parallel dispatch to the cap; budget pause; quota wall mid-Sprint pauses rather than fails; restart mid-Sprint resumes every in-flight Task; a Task removed from the sprint mid-flight escalates instead of dying; write-back never mutates title/priority/scope

### Phase G — Human Boundary surfaces *(extended)*
- [x] G1 `services/escalation.py`: raise/resolve with reason codes; `NEEDS_HUMAN` as a non-slot-holding wait state
- [x] G2 `services/feedback.py`: classify PR comments (§6.5); draft replies; **never auto-post in Team Mode**
- [x] G3 Mode setting (`solo` | `team`) and its policy differences
- [x] G4 CLI/API: escalation inbox — list, show context and draft, resolve-and-resume
- [x] G5 Notifications for every escalation, with the reason and what is needed
- [x] G6 Human-boundary guard test: no code path posts to a human or merges in Team Mode
- [x] **Tests:** each reason code escalates and resumes correctly; Team Mode drafts but does not send; Solo Mode may post; escalated Tasks free their concurrency slot; a resolved escalation returns to the exact prior state

### Phase H — Sprint artifacts *(extended with intervention metrics)*
- [x] H1 `services/sprint_report.py` reading only the event log
- [x] H2 Demo Brief generator
- [x] H3 Retro Draft including intervention count/reasons, zero-intervention share, approval-rate-by-iteration
- [x] H4 `REPORTING` state wiring; artifacts written to the data dir (and optionally the repo)
- [x] **Tests:** golden-file rendering from a synthetic event log; artifacts survive partial data; intervention metrics computable **from events alone** (the §1.5 guarantee)

### Phase I — Sprint acceptance test *(extended: both modes)*
- [x] I1 Solo Mode E2E with MockAgent + FileScrumProvider: 3 Tasks, one with ordered Subtasks, one failing review twice, one receiving PR feedback
- [x] I2 Team Mode E2E: a PR comment requiring a human reply escalates, is resolved by a simulated human, and execution resumes
- [x] I3 The same Sprint crossing a simulated quota window
- [x] I4 The same Sprint with a daemon kill and restart mid-flight
- [x] I5 Assert: all Tasks terminal, PRs opened, Demo and Retro generated, full event trail, every intervention recorded with a reason
- [x] **Tests:** this phase *is* the test

### Phase J — Documentation, ADRs, verification
- [x] J1 ADRs 0003–0013 (§10)
- [x] J2 ARCHITECTURE.md: renumber shipped publish/API work to v0.1.5; add the Scrum layer; new §16 for the execution/system-of-record split and the Human Boundary
- [x] J3 USAGE.md: Solo and Team Mode workflows; README repositioning as an orchestration plane
- [x] J4 Full suite green (344), ruff clean, CLI smoke, `scripts/test-v02.sh sprint` runs a whole sprint unattended. **Live GitHub publish still unverified — owner: Feifei**

### Phase K — Azure DevOps enterprise validation *(new)*
- [x] K1 `AzureDevOpsScrumProvider`: iterations, work items, ordered children, acceptance criteria; PAT/enterprise auth via ambient config
- [ ] K2 `AzureDevOpsVcsProvider`: repos, push, PR create/update, review threads, merge
- [x] K3 The Scrum provider passes the contract suite (generalized so it is no longer written around the file provider's fixture). VCS side pending K2
- [x] K4 On-prem/private-instance concerns: custom base URL, self-signed certs, proxies, no public egress
- [ ] K5 **First real Sprint** on a private ADO project, Team Mode, with human review
- [ ] K6 Record the intervention log from that Sprint as the v0.2 baseline for §1.5
- [x] **Tests:** contract suite + 25 adapter tests against recorded ADO fixtures; runbook in `docs/azure-devops.md`. Live smoke test still owed

---

## 10. ADRs to record

| ADR | Decision | Why it needs recording |
|---|---|---|
| 0003 | Branch and worktree belong to the Task execution, not the Run | Reverses a v0.1 decision; touches the most code |
| 0004 | A review is a Run with `role=reviewer` | Buys quota/resume/adoption for review at zero cost |
| 0005 | Structured `REVIEW.json`; malformed never approves | Fail-closed is a safety property |
| 0006 | Sprint-level concurrency and quota budgeting | Parallelism multiplies quota burn |
| 0007 | `merge_policy` defaults to manual; auto-merge is Solo-only | Trust boundary, hardest to win back |
| 0008 | Implicit single Subtask | Removes a class of branching |
| 0009 | `VcsProvider` generalized before a second provider exists | Knowingly breaks rule-of-three; justified by the ADO target |
| **0011** | **ShellMate is never the system of record for Scrum entities** | The defining architectural constraint of v0.2 |
| **0012** | **Human Boundary: escalation reason codes and the drafts-not-sends rule** | A product commitment enforced in code, not a config flag |
| **0013** | **File-based Scrum provider for Solo Mode and testing** | Keeps the port honest without a network dependency, and keeps the human as author |
| 0010 | No AI task creation in v0.2 | Now *structurally* enforced: there is no table to write |

---

## 11. Risks, honestly

**Reviewer rubber-stamping.** The same model reviewing its own output may approve
uncritically, making the loop theatre. Gates are the objective backstop; approval-rate-by-
iteration in the Retro makes the failure visible. If it shows near-100% first-pass approval,
the loop is not working and should be reconsidered rather than tuned.

**Quota is the binding constraint, and parallelism worsens it.** A 3-task Sprint can consume
a week of quota. Low default concurrency, Sprint budgets and honest per-Sprint cost reporting.

**Phase B is a real refactor.** Worktree ownership moving from Run to Task touches the
supervisor, checkpointer, publisher and adoption. Scheduled second, with the v0.1 path kept
as a passing regression suite throughout.

**Provider drift.** Because we are not the system of record, work items change under us
mid-Sprint. §6.2 handles it; the risk is subtle bugs where cached refs go stale. Re-read
every tick; never cache across ticks.

**Enterprise reality (Phase K).** Private ADO means custom base URLs, self-signed
certificates, proxies, restricted egress and PAT scopes — none of which appear in a GitHub
test. This is why Phase K is a real phase rather than an afterthought, and why the first
real Sprint is part of it.

**Escalating too much or too little.** Escalate on everything and the product is a
notification firehose; escalate on nothing and it oversteps a human boundary. The
intervention log from Phase K is the calibration data. Bias toward escalating in Team Mode.

**The simpler alternative worth stating.** A team could get most of this value from v0.1.5
plus a script that submits tasks in order. What v0.2 adds is the review loop, PR feedback
handling, boundary-aware escalation and Sprint reporting. If those don't earn their keep in
the first real Sprint, the orchestration layer is not justified and we should say so.

---

## 12. Explicitly out of scope for v0.2

**v0.3 (enterprise / private deployment):** GitLab, Bitbucket, Jira; additional internal Git
hosts; self-hosted LLMs; RBAC; audit export; policy controls; secrets management; enterprise
SSO; multi-project and multi-team; deployment hardening. *(ADO is pulled into v0.2 only
because it is the validation environment.)*

**v0.4+ (AI-assisted Scrum):** AI sprint planning, estimation, task decomposition, risk
identification, progress prediction, bottleneck prescription. Humans still own planning.

**Long-term (documented direction, not work):** an AI-native product-development cycle where
the human owns *what to build*, *the high-level plan and priorities*, and *final product
validation*, while the rest becomes progressively autonomous:

```
Spec → Planning → Task generation/decomposition → Sprint execution → Coding
     → Review → Testing → Deployment → Product validation → Experimentation / A/B
     → feedback into the next planning cycle  ↺
```

Also long-term: shrinking final human validation itself through automated verification,
visual validation and controlled A/B testing. None of this is v0.2 work.

---

## 13. Product Thesis

ShellMate is not an AI coding assistant, and it is not a project-management system. It is an
orchestration layer that sits between an organisation's existing system of record and the
coding agents that do the work, turning a human-defined Sprint into executed, reviewed,
tested and PR-ready software with as little human involvement as the work honestly allows.
Its defining discipline is the Human Boundary: it automates the entire engineering execution
loop — implement, review, fix, test, commit, push, open PRs, absorb feedback — while
stopping at every point that requires human judgment or human-to-human collaboration, where
it drafts rather than acts. It never authors or redefines the user's work: Sprints, Tasks,
priorities and acceptance criteria remain human-owned and live in the tracker the
organisation already uses. Success is therefore measured not by how much code the AI writes
but by how little human intervention a real Sprint required — and the long-term direction is
to keep lowering that number until the human's role narrows to deciding what to build and
validating that it was built well.
