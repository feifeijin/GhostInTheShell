# ShellMate v0.2 — Scrum Orchestration: Implementation Plan

**Status:** plan for review · **Date:** 2026-08-02 · **Supersedes:** the "v0.2 = publish + API" line in ARCHITECTURE.md §10
**Builds on:** [PLAN.md](PLAN.md) (v0.1, complete) · **Language:** Python ≥3.10, asyncio
**Method unchanged:** small tasks, phase by phase, tests at every phase boundary, one git commit per phase.

---

## 0. The acceptance question

Everything below exists to make this answerable with *yes*:

> A human creates a Sprint, defines its Tasks and ordered Subtasks, presses Start, and
> walks away. Multiple AI agents execute Tasks concurrently, review each other's work,
> fix review findings, open PRs, respond to further review feedback, and the Sprint
> finishes with a complete audit, notification and documentation trail.

**v0.2 definition of done:** a Sprint containing ≥3 Tasks — one with ordered Subtasks,
one that fails review twice before passing, one that receives PR feedback after opening —
runs to completion unattended, produces merged-ready PRs, and generates a Demo Brief and
Retrospective Draft. Crossing a quota window mid-Sprint must not break it.

---

## 1. What v0.1 already gives us (do not rebuild)

v0.1 is the **Agent Control Plane**: the layer that makes one unit of agent work survive
reality. Every item below is shipped, tested, and stays as-is.

| Capability | Why it matters for Scrum |
|---|---|
| Run FSM + per-run Supervisor | Every Task execution, **and every review**, is a Run |
| Quota detection, wait, auto-resume | A Sprint spanning days crosses many quota windows |
| Checkpoints + ledger resume | A Sprint survives daemon restarts mid-Task |
| Adoption on restart | The Sprint continues after a crash without human input |
| git worktree isolation | Concurrent Tasks cannot corrupt each other |
| Verification gates + bounded feedback | The objective backstop under subjective AI review |
| Budgets, retry policy, fatal-error classification | Stops a Sprint burning a week of quota on one bad Task |
| Append-only event log | **This is what Demo and Retro artifacts are generated from** |
| SQLite/WAL store, event bus, notifications, CLI, REST/WS, Telegram | Unchanged; Sprint objects extend them |
| Publishing: VcsProvider seam, push, PR from ledger | Already exists — v0.2 generalizes rather than starts it |

**Positioning:** v0.1 is the *runtime*. v0.2 is the *orchestration layer above it*. The
Sprint Orchestrator decides **what** should run; the Scheduler and Supervisor remain the
only things that know **how** to run it.

```
              Scrum Layer          ← NEW in v0.2
                  │
          Sprint Orchestrator      ← NEW
                  │
           Task Coordinator        ← NEW (review/fix loops, PR loop)
                  │
            Run Scheduler          ← v0.1, modified: takes work from the orchestrator
                  │
             Supervisor            ← v0.1, unchanged
                  │
            Agent Adapter          ← v0.1, unchanged (roles are prompt-level, not adapter-level)
                  │
           Claude / Mock / …
```

### 1.1 Version-numbering correction (read this)

What shipped as "v0.2 — publish + REST API" is folded into the foundation and renumbered
**v0.1.5**. It is not lost and not redone: the `VcsProvider` port, GitHub adapter,
`PUBLISHING` state and REST API become inputs to this plan. ARCHITECTURE.md §10 is updated
accordingly in Phase J. Calling two different things "v0.2" would be the kind of ambiguity
that costs a week later.

---

## 2. Domain model

Minimum viable Scrum. Not a Jira replacement — v0.3+ integrates with real trackers.

```
Project
  └── Sprint            (goal, dates, state)
       └── Task         (human-created, human-prioritised)
            └── Subtask (human-ordered; optional)
                 └── Run  (role=developer | reviewer)   ← v0.1 object, extended
                      ├── Events
                      └── Checkpoints
```

### 2.1 New entities

**`Sprint`** — `id`, `project_id`, `name`, `goal`, `state`, `started_at`, `ends_at`,
`closed_at`, `max_concurrent_tasks`, `budget` (Sprint-wide cost/token ceiling).

**`Task`** (extends v0.1 `Task`) — adds `sprint_id`, `state` (new Task FSM), `priority`
(already present), `acceptance_criteria`, `branch`, `worktree_path`, `pr_url`,
`review_iterations`, `pr_review_iterations`, `blocked_reason`.

**`Subtask`** — `id`, `task_id`, `order` (int, human-defined), `title`, `prompt`, `state`,
`created_at`. **Ordering is authoritative and never inferred.**

**`ReviewCycle`** — `id`, `task_id`, `iteration`, `kind` (`local` | `pr`), `reviewer_run_id`,
`verdict` (`approved` | `changes_requested` | `error`), `blocking_findings`,
`nonblocking_findings`, `summary`, `created_at`.

**`Finding`** — `id`, `review_cycle_id`, `severity` (`blocking` | `advisory`), `file`,
`line`, `message`. Stored structured so the Retro can aggregate them.

**`AgentRole`** — enum: `developer`, `reviewer`. Roles are a **prompt-composition and
policy concern**, not a new adapter type: a Reviewer is a Claude Code run with a different
system prompt, a different output contract, and read-mostly permissions.

### 2.2 Simplifying decisions (each becomes an ADR)

- **Implicit single Subtask.** A Task without Subtasks is treated as having exactly one
  implicit Subtask covering the whole Task. Every code path handles one shape.
- **A review is a Run.** Reviewer work reuses the entire control plane — quota waiting,
  checkpoints, adoption, budgets — for free. No parallel execution mechanism.
- **Branch and worktree belong to the Task, not the Run.** All Subtasks, review fixes and
  PR fixes for a Task commit to one branch and produce one PR. *This is the largest change
  to existing code* and is scheduled early (Phase B) because everything else depends on it.
- **No AI task creation.** Sprint, Task, Subtask, order and priority are human-authored.
  The orchestrator may only *select and execute*. Enforced by having no code path that
  writes Tasks other than human-facing CLI/API endpoints.

---

## 3. State machines

### 3.1 Sprint FSM

```
PLANNING ──start──> ACTIVE ──all tasks terminal──> REPORTING ──> CLOSED
              │                                        │
              └────────── cancel ───────────────────> CANCELLED
ACTIVE ──human pause──> PAUSED ──resume──> ACTIVE
```

`REPORTING` exists so Demo/Retro generation is a real state with its own failure handling,
not a side effect of closing.

### 3.2 Task FSM (the heart of v0.2)

```
BACKLOG ──sprint starts, deps satisfied──> READY
   READY ──orchestrator dispatches──> IN_PROGRESS      (developer Run)
   IN_PROGRESS ──subtasks remain──> IN_PROGRESS        (next ordered Subtask)
   IN_PROGRESS ──work done, gates pass──> IN_REVIEW    (reviewer Run)
   IN_REVIEW ──changes_requested, iterations left──> REWORK
   REWORK ──developer Run──> IN_REVIEW                 ← LOOP 1 (bounded)
   IN_REVIEW ──approved──> PUBLISHING
   IN_REVIEW ──iterations exhausted──> NEEDS_HUMAN
   PUBLISHING ──push + PR open──> IN_PR_REVIEW
   IN_PR_REVIEW ──changes requested (human or bot)──> PR_REWORK
   PR_REWORK ──developer Run + push──> IN_PR_REVIEW    ← LOOP 2 (bounded)
   IN_PR_REVIEW ──approved──> MERGING | AWAITING_MERGE
   MERGING ──merged──> DONE
   AWAITING_MERGE ──human merges──> DONE
   any ──unrecoverable──> BLOCKED / NEEDS_HUMAN
   any ──human──> CANCELLED
```

Both loops are explicit, both bounded, both escalate to a human rather than spinning.
`AWAITING_MERGE` vs `MERGING` is the `merge_policy` switch (§6.3).

### 3.3 Run FSM

**Unchanged.** Runs gain `role`, `subtask_id`, `review_cycle_id` fields — no new states.
This is the point of the layering: the reliability machinery doesn't know Scrum exists.

---

## 4. Reviewer Agent design

The hardest correctness problem in v0.2. Three concrete decisions:

**Structured verdict, not prose.** The reviewer writes `.shellmate/REVIEW.json` in the
worktree (excluded from commits like all `.shellmate/` metadata):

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

Missing or unparseable file → `verdict = error`, treated as a failed review iteration, not
as an approval. **Never fail open.**

**Only blocking findings force rework.** Advisory findings are recorded, surfaced in the
PR body and the Retro, and do not cost an iteration. Without this split, review loops
never converge on style nits.

**Rubber-stamping is a real risk.** The same model reviewing its own work will approve too
readily. Mitigations, in order of strength: the objective gates still run and cannot be
talked around; the reviewer gets a *fresh session with no developer context* (only the diff,
the Task goal and acceptance criteria); the reviewer may use a different model
(`reviewer_model` config); and human PR review remains the default final approval. We should
measure this — the Retro reports approval rate per iteration, so a reviewer that approves
100% on iteration 1 is visible.

**Bounds:** `max_review_iterations` (default 3) and `max_pr_review_iterations` (default 2),
per Task, plus the Sprint budget as a global ceiling.

---

## 5. VcsProvider generalization

v0.1.5 shipped a GitHub-shaped port. v0.2 widens it to the conceptual surface, keeping all
provider specifics in adapters:

```
VcsProvider
 ├── available()                      → (bool, reason)
 ├── push(branch, remote, force)
 ├── open_or_update_pr(head, base, title, body)   → PullRequest
 ├── pr_status(head)                  → state, checks, mergeable
 ├── pr_reviews(head)                 → [ReviewComment]   ← NEW: ingest human/bot feedback
 └── merge(head, method)              → MergeResult       ← NEW: opt-in
```

`GitHubProvider` (exists, extend) → `GitLabProvider`, `BitbucketProvider` are v0.3. The
core domain must not import anything provider-specific; the contract test suite is the
enforcement mechanism, exactly as with `AgentAdapter`.

**Ingesting PR feedback** is the piece with no v0.1 analogue: poll `pr_reviews`, convert
unresolved comments into `Finding`s, and feed them to a developer Run as `PR_REWORK`. This
is also where CI status lands (§6.4).

---

## 6. Sprint Orchestrator

A reconciliation loop at the Sprint level — deliberately the same pattern as the Supervisor,
one layer up. It **never** talks to agents; it decides what is ready and hands work to the
existing Scheduler.

### 6.1 Each tick

1. Load the active Sprint (one per project in v0.2).
2. Compute ready Tasks: `state == READY`, priority order, human-defined only.
3. Respect Subtask `order` — a Task advances one Subtask at a time.
4. Start Tasks up to `sprint.max_concurrent_tasks` and the project's run concurrency.
5. Advance Tasks whose Runs reached terminal states (drive the Task FSM).
6. Poll PR state for Tasks in `IN_PR_REVIEW`.
7. Update Sprint progress; emit events.
8. When all Tasks are terminal → `REPORTING`.

### 6.2 Concurrency and quota — the sharpest new risk

Three parallel Tasks burn quota three times faster, and the quota wall then stalls the whole
Sprint at once. Mitigations in v0.2: `max_concurrent_tasks` (default **2**, not unlimited);
a Sprint-level budget that pauses dispatch rather than failing Tasks; and quota-aware
dispatch — do not *start* a new Task when the tracker predicts the window is nearly spent,
because a half-done Task is more expensive than an unstarted one.

### 6.3 Merge policy

`merge_policy = manual | auto_on_approval`, default **manual**. Default v0.2 behaviour is
`AWAITING_MERGE`: ShellMate opens the PR, responds to feedback, and stops. Auto-merge is
opt-in per project and additionally requires CI green and no unresolved blocking findings.
Shipping auto-merge as the default would be the fastest way to lose a user's trust
permanently.

### 6.4 CI

CI status is read through `pr_status`. A red build produces `Finding`s the same way a human
review comment does, so **one mechanism handles gates, AI review, human review and CI**.

---

## 7. Sprint artifacts

Both are generated **from the event log** — the payoff for v0.1's append-only design. No new
tracking data is required.

**Demo Brief** (`docs/sprints/<sprint>/DEMO.md`): Sprint Goal; completed vs incomplete
Tasks; per-Task one-line change summary and PR link; suggested demo sequence following Task
order; known limitations (advisory findings, `NEEDS_HUMAN` Tasks); metrics (Tasks done,
PRs merged, files changed).

**Retrospective Draft** (`docs/sprints/<sprint>/RETRO.md`): completed vs incomplete;
blocked Tasks with reasons; failed Runs and retry counts; review iteration histogram;
quota interruptions and total wait time; most common finding categories; bottleneck analysis
(where wall-clock actually went); suggested process improvements, clearly marked as
suggestions.

Both are drafts for a human meeting. ShellMate does not run the Demo or the Retro.

---

## 8. Component impact

| Component | Action | Note |
|---|---|---|
| `core/fsm.py` | **Extend** | Add Task and Sprint FSMs alongside the Run FSM |
| `core/models.py` | **Extend** | Sprint, Subtask, ReviewCycle, Finding, AgentRole; Task/Run fields |
| `core/ports.py` | **Extend** | `VcsProvider` widened; `ReviewVerdict` type |
| `adapters/store/sqlite.py` | **Extend** | Migration `0003_scrum.sql`; new repositories |
| `services/workspace.py` | **Modify** | Worktree lifetime moves Run → Task (**highest-risk change**) |
| `services/supervisor.py` | **Modify** | Accept `role`; emit run outcome for the Task FSM; reuse everything else |
| `services/scheduler.py` | **Modify** | Stop pulling `PENDING` tasks globally; execute what the orchestrator dispatches |
| `services/publish.py` | **Modify** | Publish per Task; PR body includes review history |
| `adapters/vcs/github.py` | **Extend** | `pr_reviews`, `merge` |
| `services/orchestrator.py` | **NEW** | Sprint reconciliation loop |
| `services/task_coordinator.py` | **NEW** | Task FSM driver; both review loops |
| `services/review.py` | **NEW** | Verdict parsing, finding classification, iteration bounds |
| `services/roles.py` | **NEW** | Role → system prompt, permission mode, output contract |
| `services/sprint_report.py` | **NEW** | Demo Brief + Retro Draft from the event log |
| `cli/`, `api/` | **Extend** | sprint/task/subtask verbs and endpoints |
| Everything else | **Unchanged** | bus, store core, checkpointer, ledger, quota, gates, notify, channels, adapters |

---

## 9. Phased plan

Each phase: small tasks, tests at the boundary, one commit. Phases B and D carry the risk;
they are scheduled early and get the heaviest tests.

### Phase A — Scrum domain and persistence
- [ ] A1 `core/models.py`: `Sprint`, `Subtask`, `ReviewCycle`, `Finding`, `AgentRole`; extend `Task`, `Run`
- [ ] A2 `core/fsm.py`: `TASK_TRANSITIONS`, `SPRINT_TRANSITIONS`, guards, terminal/wait sets
- [ ] A3 Migration `0003_scrum.sql`; store repositories for the new entities
- [ ] A4 Events: `sprint.*`, `task.*`, `review.*`, `pr.*` added to the taxonomy (additive only)
- [ ] **Tests:** every legal/illegal Task and Sprint transition; round-trip persistence; implicit-single-Subtask normalisation; migration idempotency on a populated v0.1 database

### Phase B — Task-owned branch and worktree (highest risk)
- [ ] B1 Move worktree/branch creation from Supervisor(Run) to Task lifecycle
- [ ] B2 Multiple sequential Runs share one Task worktree; adoption still works
- [ ] B3 Branch naming from Task, not Run: `agent/<sprint>/<task-slug>`
- [ ] B4 Concurrency guard: one active Run per Task, N Tasks in parallel
- [ ] **Tests:** three Runs on one Task produce one branch; two Tasks never share a worktree; kill mid-Task and adopt; the v0.1 single-task path still passes unchanged

### Phase C — Roles and the Developer agent
- [ ] C1 `services/roles.py`: role → system prompt, permission mode, output contract
- [ ] C2 Developer role executes one ordered Subtask at a time, ledger per Task
- [ ] C3 Task FSM advances through Subtasks in `order`
- [ ] **Tests:** subtask order respected under shuffled insertion; a Task with no Subtasks behaves exactly as v0.1; developer prompt includes acceptance criteria

### Phase D — Reviewer agent and bounded local review loop
- [ ] D1 Reviewer role: fresh session, diff + goal + criteria, read-mostly permissions
- [ ] D2 `.shellmate/REVIEW.json` contract; `services/review.py` parser; malformed → `error`, never approval
- [ ] D3 Blocking vs advisory classification; only blocking triggers `REWORK`
- [ ] D4 Iteration bounds → `NEEDS_HUMAN` with a notification on exhaustion
- [ ] D5 `MockAgent` review scenarios (approve / request changes / malformed / crash)
- [ ] **Tests:** approve-first-time; two rework rounds then approve; exhaustion escalates and does not loop; malformed verdict never approves; advisory-only findings do not cost an iteration

### Phase E — VcsProvider generalization and the PR loop
- [ ] E1 Widen the port: `pr_reviews`, `merge`, richer `pr_status`
- [ ] E2 GitHub adapter implements them; contract test suite for providers
- [ ] E3 Ingest PR comments and CI failures as `Finding`s → `PR_REWORK`
- [ ] E4 `merge_policy`; default `manual` → `AWAITING_MERGE`
- [ ] **Tests:** fake provider drives request-changes → fix → push → approve; CI-red becomes findings; auto-merge refuses on red CI or unresolved blocking findings; idempotent re-push updates one PR

### Phase F — Sprint Orchestrator
- [ ] F1 `services/orchestrator.py` reconciliation tick
- [ ] F2 Ready-task discovery honouring human priority; no dependency inference
- [ ] F3 Concurrency + Sprint budget + quota-aware dispatch
- [ ] F4 Task lifecycle advancement from Run outcomes
- [ ] F5 Adoption: rebuild Sprint state after daemon restart
- [ ] **Tests:** priority ordering; parallel dispatch to the cap; budget pause; a quota wall mid-Sprint pauses rather than fails; restart mid-Sprint resumes every in-flight Task

### Phase G — Human surfaces
- [ ] G1 CLI: `sprint create/start/status/pause/close`, `task add/order`, `subtask add`
- [ ] G2 REST: sprint and subtask endpoints; sprint progress in `/v1/sprints/<id>`
- [ ] G3 Notifications: sprint started, task done, review escalation, PR opened, sprint finished
- [ ] G4 Human boundary check: no code path creates Tasks except human-facing surfaces
- [ ] **Tests:** CLI/API parity; a grep-level test asserting the orchestrator never writes Tasks

### Phase H — Sprint artifacts
- [ ] H1 `services/sprint_report.py` reading only the event log
- [ ] H2 Demo Brief generator
- [ ] H3 Retrospective Draft generator, including the reviewer approval-rate metric
- [ ] H4 `REPORTING` state wiring; artifacts committed to the repo or written to the data dir
- [ ] **Tests:** golden-file rendering from a synthetic event log; artifacts survive missing/partial data

### Phase I — Sprint acceptance test (the definition of done)
- [ ] I1 E2E with MockAgent: 3 Tasks, one with ordered Subtasks, one failing review twice, one receiving PR feedback
- [ ] I2 Same Sprint crossing a simulated quota window
- [ ] I3 Same Sprint with a daemon kill and restart mid-flight
- [ ] I4 Assert: all Tasks terminal, PRs opened, Demo and Retro generated, full event trail
- [ ] **Tests:** this phase *is* the test

### Phase J — Documentation, ADRs, verification
- [ ] J1 ADRs 0003–0010 (§10)
- [ ] J2 ARCHITECTURE.md: renumber shipped publish/API work to v0.1.5; add the Scrum layer to §2/§3; new §16 for the Scrum domain
- [ ] J3 USAGE.md: the Sprint workflow; README repositioning
- [ ] J4 Full suite green, ruff clean, fresh-install smoke, live GitHub publish re-verified

---

## 10. ADRs to record

| ADR | Decision | Why it needs recording |
|---|---|---|
| 0003 | Branch and worktree belong to the Task, not the Run | Reverses a v0.1 decision; touches the most code |
| 0004 | A review is a Run with `role=reviewer` | Buys quota/resume/adoption for review at zero cost |
| 0005 | Structured `REVIEW.json` verdict; malformed never approves | Fail-closed is a safety property, not a detail |
| 0006 | Sprint-level concurrency and quota budgeting | Parallelism multiplies quota burn; the constraint is new |
| 0007 | `merge_policy` defaults to manual | Trust boundary; the one hardest to win back |
| 0008 | Implicit single Subtask | Removes an entire class of branching |
| 0009 | `VcsProvider` generalized beyond GitHub before a second provider exists | Knowingly breaks the rule-of-three; justified by v0.3 enterprise targeting |
| 0010 | No AI task creation in v0.2 | The human/AI boundary is a product commitment, enforced in code |

---

## 11. Risks, honestly

**Reviewer rubber-stamping.** The same model reviewing its own output may approve
uncritically, making the review loop theatre. Gates remain the objective backstop; the Retro
measures approval-rate-by-iteration so the failure is visible; `reviewer_model` allows a
different model. If the metric shows near-100% first-pass approval, the loop is not working
and should be reconsidered rather than tuned.

**Quota is the binding constraint, and parallelism makes it worse.** A 3-task Sprint may
consume a week of quota. Sprint budgets and a low default concurrency are the mitigation;
honest cost reporting per Sprint is required so the user can see it.

**Phase B is a real refactor.** Moving worktree ownership from Run to Task touches the
supervisor, checkpointer, publisher and adoption. It is scheduled second, with the v0.1
single-task path kept as a passing regression suite throughout.

**Scope creep toward Jira.** The domain model must stay minimal. Every field beyond what the
orchestration loop reads is a liability; v0.3 integrates with real trackers rather than
becoming one.

**The simpler alternative worth stating.** A team could get most of this value from v0.1.5
plus a shell script that submits tasks in order. What v0.2 adds beyond that is the review
loop, PR feedback ingestion, and Sprint reporting. If those three don't earn their keep in
the first real Sprint, the orchestration layer is not justified and we should say so.

---

## 12. Explicitly out of scope for v0.2

Deferred to **v0.3 (enterprise/private):** GitLab/Bitbucket/internal Git providers,
self-hosted LLMs, RBAC, audit export, policy controls, secrets management, enterprise auth,
multi-project and multi-team, deployment hardening.

Deferred to **v0.4+ (AI-assisted Scrum):** AI sprint planning, estimation, task
decomposition, risk identification, progress prediction, bottleneck *prescription*. Humans
still own planning decisions at that stage.

Deferred to **long-term:** the autonomous product-development loop. It is the architectural
direction, not this quarter's work.
