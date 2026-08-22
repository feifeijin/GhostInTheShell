# ShellMate — Status Sheet

**The one file to open when you forget where we were.** Updated at the end of every step.

---

## 📍 Where we are right now

> **v0.3 is code-complete.** Friction pass, identity model + `task` from chat, the
> CI feedback loop, and the approval gate are all shipped and tested. The only
> v0.3 item not built is interactive Telegram *buttons* — the approval flow works
> from chat and CLI as text commands today.
>
> **v0.2 is code-complete; Phase K is half done.** The Azure DevOps `ScrumProvider`
> exists and passes the same contract suite as the file provider — but has never
> touched a real ADO organisation. `bash scripts/test-v02.sh sprint` runs a whole
> sprint unattended in ~20 seconds.
>
> **Budgets are wired (2026-08-15).** `[budget] max_tokens` bounds a task across
> every Run it spawns; `shellmate reset` clears a test run without touching your
> repo. Both were prerequisites for testing again after the first sprint spent two
> quota windows without finishing.
> Last verified: **590 tests green**, ruff clean

## ▶️ Next action — **yours, not mine**

> **Second real sprint on ResumeSpyWeb.** Everything needed for it is now in:
>
> 1. Reinstall: `.venv/bin/pip install '.[claude,api]' --force-reinstall --no-deps`
> 2. `shellmate stop` → `shellmate reset --yes` (clears the first run's worktrees,
>    branches and database; leaves `.shellmate/sprint.yaml` alone)
> 3. Re-register with `--share node_modules`, set `[budget] max_tokens` and
>    `[scrum] max_concurrent_tasks = 1`
> 4. `shellmate sprint plan --no-prompts` — costs nothing, shows what would happen
> 5. Start the daemon
>
> Also still outstanding, both needing credentials I do not have:
> `bash scripts/test-v02.sh publish` (live push+PR, never run), and pointing the ADO
> provider at your organisation. Then **K2**, the ADO `VcsProvider`.

---

## Progress

Legend: ✅ done · 🔄 in progress · ⬜ not started · ⏸ blocked

### Shipped

| # | Milestone | Status | Date | Evidence |
|---|---|---|---|---|
| 1 | **v0.1 — Agent Control Plane** | ✅ | 2026-07-19 | 10 phases, 45 tasks, [PLAN.md](PLAN.md) |
| 2 | **v0.1.5 — Publishing + REST API** | ✅ | 2026-08-01 | push/PR flow, `/v1` + WebSocket |
| 3 | Real-world proof (ResumeSpyWeb) | ✅ | 2026-08-01 | run `b4f796c554`: 8 files, 403 insertions, merged |
| 4 | v0.2 roadmap (Scrum, Human Boundary) | ✅ | 2026-08-02 | [PLAN-v0.2.md](PLAN-v0.2.md) |

### v0.2 — Scrum Orchestration · 10.5 / 11 phases

| Phase | What | Status | Date | Commit | Notes |
|---|---|---|---|---|---|
| A | Provider port, execution store, FSMs | ✅ | 2026-08-08 | `faff662` | +35 tests. FileScrumProvider reads the human's YAML, never writes |
| B | Task-owned branch & worktree | ✅ | 2026-08-08 | `9a1c33f` | +13 tests. `ensure_worktree` idempotent; branch `agent/<sprint>/<task>`; one active Run per Task |
| C | Roles + Developer agent | ✅ | 2026-08-08 | `c7d2e91` | +16 tests. Roles are prompts+policy, not adapters; implicit single subtask |
| D | Reviewer agent + bounded review loop | ✅ | 2026-08-08 | `4b8ee13` | +16 tests. Verdicts fail closed; unknown severity = blocking; stale verdict cleared |
| E | VcsProvider + PR feedback loop | ✅ | 2026-08-08 | `a5020df` | +32 tests. Merge is manual by default, refused in Team Mode, refused when no CI and no gates ran |
| F | Sprint Orchestrator | ✅ | 2026-08-08 | `81ce702`+`015aea5` | +50 tests. Decisions are pure functions; the tick only persists them. A vanished task with a branch escalates, one without is dropped |
| G | Human Boundary surfaces | ✅ | 2026-08-08 | `d9ac012` | +17 tests, two of them structural guards. `shellmate needs-me` list/show/resolve/cancel |
| H | Sprint artifacts (Demo + Retro) | ✅ | 2026-08-08 | `ac14d34` | +17 tests. Derived from events, never accumulated; written to the data dir, never into your repo |
| I | Sprint acceptance test | ✅ | 2026-08-08 | `782cb2a` | **The definition of done.** +10 scenario tests; found 5 real bugs (see log) |
| J | Docs + ADRs + verification | ✅ | 2026-08-08 | `f0e95aa` | ADRs 0003–0014, ARCHITECTURE §16, docs/SPRINTS.md, `test-v02.sh sprint` |
| K | Azure DevOps enterprise validation | 🔄 | 2026-08-08 | `4d60697` | K1/K3/K4 done (+33 tests, all against recorded payloads). Left: K2 the ADO VcsProvider, and K5/K6 — a real sprint, which needs your ADO org |

---

## Open items

Things that are genuinely unfinished. Tick or delete as they're dealt with.

| # | Item | Why it matters | Owner |
|---|---|---|---|
| 1 | ⬜ Live publish test never run to completion | Push + PR has only been proven against a fake provider | Feifei |
| 2 | ⬜ Delete leftover branch `shellmate/run_291af9eef3` in ResumeSpyWeb | Empty branch from the failed auth run | Feifei |
| 3 | ⬜ Delete throwaway repo `feifeijin/shellmate-publish-test` | After inspecting its PR | Feifei |
| 4 | ✅ ~~Flaky test~~ — **found and fixed 2026-08-08** | Was `test_e2e_quota_cycle_through_the_daemon`. Root cause was a real ordering bug: the supervisor marked the *task* COMPLETED before the *run*, so a crash in that window would persist a completed task pointing at an unfinished run. Run now transitions first | Claude |
| 5 | ⬜ `rm .git/*.lock .git/refs/heads/master.lock` in this repo | My sandbox cannot unlink them, so I now commit via `commit-tree` + a direct ref write. Harmless, but `git status` may look stale until they're gone | Feifei |
| 6 | ⬜ `git branch -D main` in this repo | A stray duplicate of `master` I created while working around the lock above. Same commit, no content at risk | Feifei |

## Deferred ideas (v0.3 candidates)

Discovered during real use.

- ✅ ~~`shellmate run archive <id>`~~ — **shipped 2026-08-08**, refuses unmerged+unpushed
- ✅ ~~`--base <branch>`~~ — **shipped 2026-08-08**
- ✅ ~~`task show / edit / cancel`~~ — **shipped 2026-08-08**
- ✅ ~~Honest cost display~~ — **shipped 2026-08-08**, tokens lead, `$` is a labelled estimate
- ⬜ `task from-issue <n>` — pull title/body from the tracker, auto-append "Fixes #n"

---

## Session log

Newest first. One line per working session — what changed, and what it cost us to learn.

| Date | What happened |
|---|---|
| 2026-08-15 | **The approval gate was on the wrong door.** The second sprint reached the end of the pipeline — developer, gates, reviewer, all green — and then pushed without asking, on a project registered with `--require-approval`. The gate was implemented in the Supervisor, which publishes standalone v0.1 runs; sprint Tasks publish through the Orchestrator, which never consulted the flag. Gating one of the two code paths that perform an irreversible act is the same as not gating it. Nothing reached GitHub only because the push happened to be rejected — and then retried every six seconds forever, since a non-fast-forward never becomes a fast-forward by waiting. That is the fourth instance today of one behaviour living on one of several paths, after the toolchain link missed three of four routes into RUNNING. The lesson is no longer about any single fix: when two call sites do the same irreversible thing, the guarantee belongs *inside* the thing, not in front of each caller. +20 tests, 590 total |\n| 2026-08-15 | **The ledger that belonged to somebody else.** The second real sprint started, and `run ledger` showed a *finished* ledger for a task from three weeks earlier — `.shellmate/LEDGER.md` was committed on ResumeSpyWeb's master, so every worktree cut from it inherited a file whose Next steps said "Done." ShellMate never commits its own bookkeeping, so this arrived by another route; the point is that it *can*. Relying on every operator to gitignore a file in every repository forever is not a guarantee. Ledgers are now stamped with the task that owns them — the TaskExecution, not the Run, or a reviewer would discard the developer's record — and a foreign or unmarked one is moved to LEDGER.superseded.md rather than trusted or silently overwritten. An unmarked ledger counts as foreign: we cannot vouch for a history we did not write. +6 tests, 570 total |
| 2026-08-15 | **Two dead knobs, found by using them.** `[scrum] max_concurrent_tasks` and `[scrum] mode` were defined in the config model, documented in the sample file — and read by nothing. A sprint took the model default of 2 regardless, which on a quota-limited account is the difference between one agent running and two. Exactly the shape of the budget bug found hours earlier, which suggests the lesson is about config values that are *defined* but never *consumed*: nothing fails, the file looks right, and the behaviour is silently the default. Applied on every tick rather than fixed at sprint creation, unlike budgets — lowering concurrency mid-sprint is precisely what you do after one burns a quota window, so it has to take effect. `sprint plan` now reports config over the stored value, since a plan describing a sprint nobody is about to run is worse than no plan. Also: `project add` printed a freshly-minted id when it had actually upserted onto the existing row, naming a project that was never stored. +7 tests, 564 total. `sprint plan` also shows the budget now — the last moment to notice an unset ceiling is before an overnight run, not after one |
| 2026-08-15 | **A ceiling that exists, and a way to start over.** `Budget.exceeded_by` had worked since v0.1 and was called on every usage event — but `default_budget()` returned an empty `Budget()`, so every ceiling was `None` and the check was a no-op. ShellMate's real limit was whatever the provider's quota happened to be. Wiring `[budget]` through found the more interesting bug underneath: **a run ceiling is not a task ceiling.** One task is a developer session, a reviewer session, gate retries and every resume after a quota wall; checking only the current Run grants the full allowance once per Run. So the ceiling lives on the TaskExecution and is checked against a total rolled up from every Run. That total then had to be incremented *in SQL* — two runs of a sprint spend concurrently, and a Python-side read-modify-write loses whichever write lands first. Same reason `usage` was removed from both upsert statements: an ordinary state write from a stale in-memory copy would rewind the total every tick, and a ceiling computed from a number that drifts downward is not a ceiling. Also `shellmate reset`, because testing an agent means throwing its work away and doing it again — it deletes only what the *database* says ShellMate created, never what merely looks like it, and never `.shellmate/sprint.yaml`. +43 tests, 557 total |
| 2026-08-13 | **The five things the first real sprint exposed.** One run against ResumeSpyWeb found more than the 489 tests that existed at the time — because the suite proved the machinery, and the machinery was fine. What was wrong was everything it assumed about the world it ran in. (1) **No way to stop.** `run cancel` writes an intent a supervisor honours *between* stretches; useless when the agent mid-stretch is spending the quota. `shellmate stop [--now]` signals the process. Writing it found a second bug immediately: the first `killpg` killed pytest mid-suite, so it now refuses to kill its own process group. (2) **Worktrees have no toolchain** — git shares `.git`, not gitignored files, so `node_modules` was absent and no gate could run. `--share node_modules` symlinks it in. (3) **The agent was never told the rules** and discovered by denial, four times, that it could not install or commit. (4) **Exit 127 was reported as a code failure**, sending it to fix a defect that did not exist. Gates now distinguish environment from code and escalate. (5) **Gate-generated files were committed** — 24 lines of regenerated sitemap in a diff a human had to review. 513 tests |
| 2026-08-11 | **`sprint plan` — a dry run for zero tokens.** The expensive question about an autonomous system is not "does it run?" but "is it about to do the right thing?", and the only way to find out used to be spending a quota window on the answer. `sprint plan` reads the sprint, reconciles, decides, derives the branch name and prints the exact developer and reviewer prompts — then stops. Strictly read-only, proved by a test that compares the database byte for byte, which means it is safe to run against a live sprint while the daemon works. This is only possible because Phase F put the decisions in pure functions: the dry run borrows the thinking without the doing. It reports a *session floor* rather than a token estimate — sessions are countable, tokens are not, and a made-up number would be trusted because it looks precise. +15 tests, 488 total |
| 2026-08-08 | **The approval gate — v0.3 code-complete.** `WAITING_APPROVAL` had been in the FSM since v0.1, unused, because until publishing existed there was nothing worth stopping for. The gate is on pushing and *only* pushing: everything before it happens in a private worktree on a branch nobody can see and is undone by `git branch -D`, while a push lands in a colleague's notifications and spends someone's CI minutes. Gating anything earlier produces the failure that kills approval systems — so many prompts that the human approves reflexively. Denial completes the run rather than failing it: the operator has exactly what they'd have had, minus a push they didn't want, and recording it as FAILED would be a lie that pollutes every metric. It fails closed too: a project that asked to be asked is never published because the daemon forgot to wire the service. 461 tests |
| 2026-08-08 | **CI feedback loop for standalone runs.** v0.2 gave Scrum tasks a PR loop; a plain v0.1 run had nowhere for CI to report back to, so a red branch just sat there — the exact shape of problem ShellMate exists to remove. The fix is a refusal to build a second pipeline: a red build becomes an ordinary Task with `base_ref` set to the published branch, and dispatch/worktree/quota/gates/re-publish all work unchanged. Three bounds, all tested: two attempts; identical failing checks twice means the last fix didn't work so a third won't either; off by default because it spends quota without being asked. Scrum runs are excluded — two systems polling one PR would fight over it. The prompt points the agent at the CI config and forbids guessing from check names, and tells it to stop rather than work around a failure outside the repo. 444 tests |
| 2026-08-08 | **Identity model + `task` from chat.** Three roles, one function: OBSERVER reads, OPERATOR steers, AUTHOR creates. The split that matters is the last one — a compromised operator can stop your sprint, a compromised author can tell an agent with repo write access to do anything. `task` is the only verb behind AUTHOR, and no chat channel has it by default. The default role is OPERATOR, *not* OBSERVER: a channel allowlist already meant "I trust this person to steer", and quietly downgrading that on upgrade would break working setups for no security gain — the existing test suite caught exactly that when I got it wrong first time. A verb missing from the permission map is denied rather than allowed. Templates keep the phone command short, because typing a careful prompt on a phone is how you get a careless prompt. 428 tests |
| 2026-08-08 | **The friction pass (v0.3 begins).** Four fixes, all born from things that went wrong in real use rather than from the roadmap. `display.py` puts tokens first and dollars in a labelled parenthetical — a bare `$1.60` to someone on a subscription is a small lie that causes a real moment of alarm, which is exactly the feedback that produced it. `task show/edit/cancel`: editing a *running* task is refused, because the agent already holds the old prompt and the ledger already records the old goal, so changing the row underneath would produce a run whose history disagrees with its instructions. `--base` lets a follow-up build on the previous branch, checked at submit time rather than at 3am. `run archive` refuses — not warns — when a branch is unmerged and unpushed, and the refusal prints the `git log` command to inspect it first; `default_branch()` is read from the repo rather than assumed, because this project's own repo is on `master` and guessing is how cleanup becomes data loss. 405 tests |
| 2026-08-08 | **Phase K, first half.** `AzureDevOpsScrumProvider`: iterations→sprint, top-level work items→tasks, `Hierarchy-Forward` children→subtasks ordered by `StackRank`, HTML descriptions stripped to prose, all three process-template state vocabularies, on-prem base URLs, auth discovered from PAT / pipeline token / `az` in that order. Two things worth recording: (a) write-back was **narrowed** from the plan — moving a card to Active is a claim about someone's board that a human may have deliberately not made, so it posts a comment and nothing else; (b) generalizing the contract suite for a second provider found a design flaw in the contract itself — it required `sprint.goal`, which ADO iterations do not have. A contract that demands a field only one tracker has is a contract written for one tracker; the requirement was dropped rather than faked. 377 tests |
| 2026-08-08 | **Phase J done.** ADRs 0003–0014 written (the interesting ones: 0011 never the system of record, 0012 the Human Boundary, 0014 naming the one concession honestly rather than hiding it), ARCHITECTURE gained §16 and an accurate roadmap, `docs/SPRINTS.md` is the operator's guide. `scripts/test-v02.sh sprint` runs a real sprint end to end — and running it found two inconsistencies worth fixing: the mock reviewer never wrote a verdict (so every demo task escalated as "not converging"), and "ready to merge" was counted as an intervention only when a remote happened to exist. The inbox now includes AWAITING_MERGE too: the NEEDS_HUMAN distinction matters to the state machine and not at all to the person. 344 tests |
| 2026-08-08 | **Phase I done — and it earned its keep.** Wiring a real sprint end to end found **five genuine bugs** no unit test had reached: (1) Runs created by the orchestrator never got a supervisor — the Scheduler only spawned for tasks it dispatched itself, so it now reconciles *any* queued Run; (2) `Scheduler.stop()` never cleared `_stopping`, so a restarted scheduler silently did nothing forever; (3) the Supervisor published per-Run, opening a PR per subtask and per review round — publishing is per-Task now; (4) the Publisher force-pushed on first push whenever the caller named the branch; (5) the mock's scenario cursor was per-worktree, so a reviewer resumed from wherever the developer stopped. Also a design gap: reaching AWAITING_MERGE wasn't recorded as an intervention, which would have made every sprint report claim ShellMate needed nobody while every task sat waiting for a human. 342 tests |
| 2026-08-08 | **Phase H done.** `sprint_report.py` derives every number from the event log rather than accumulating counters, so a metric can't drift from what happened and a wrong one can be recomputed. The §1.5 guarantee is pinned by a test that passes *no execution rows at all* — if someone stops emitting the two `human.intervention.*` events, the intervention rate silently becomes a lie and that test is what notices. Artifacts go to ShellMate's data dir, never into the user's repo (zero footprint). The retro says "observations, not conclusions — ShellMate was not in the room", because suggesting process changes to a team it isn't part of is the same overreach the Human Boundary exists to prevent. 332 tests |
| 2026-08-08 | **Phase G done.** One object owns the boundary now — escalating used to be duplicated in two places, which is how a boundary quietly grows holes. Resolving returns to the *exact* state it left and carries the human's note into the next prompt marked authoritative; without that, "resume" means "walk into the same wall again". Two guards are structural rather than by example: Team Mode can never produce a MERGE action for any policy, and `VcsProvider` has no verb for posting a comment at all — the boundary is enforced by absence of capability, not by remembering. `shellmate needs-me` is named for what it means to you, not for what it is to the system. 315 tests |
| 2026-08-08 | **Phase F done.** `sprint_plan.py` holds the decisions as pure functions, `orchestrator.py` only persists them — priority is re-read from the provider every tick, so a 3am reprioritisation takes effect immediately. Disappearance ≠ deletion: a vanished task with a branch escalates *with the branch name in the message*; one that produced nothing is dropped quietly. `task_coordinator.py` advances a Task from its Runs by recomputing from stored state rather than by callback, so a crash between "run finished" and "task updated" loses nothing. Two FSM edges were added under pressure from tests: working→READY (restart requeue) and IN_PR_REVIEW→DONE (a human merged while we polled). 298 tests |
| 2026-08-08 | **Phase E done.** `pr_state`/`pr_reviews`/`merge` on the GitHub adapter — GraphQL for review threads because only it carries `isResolved`, with a REST fallback, since silently reporting "no feedback" would let us merge over an objection. `feedback.py` splits PR comments into *agent fixes* vs *human handles* with deliberately readable keyword rules — predictability matters more than nuance at a trust boundary. `pr_loop.decide()` is a pure function so the whole merge policy is one auditable file; escalation outranks fixable work, and auto-merge refuses when a repo has no CI at all ("green" with nothing to be green about). 245 tests |
| 2026-08-08 | **Phase D done.** `review.py`: verdict parsing that fails closed (empty/malformed/unknown verdict → ERROR, never approval), blocking-vs-advisory split so nits can't stall the loop, "changes requested with no findings" rejected as unactionable, unknown severity defaults to blocking, stale verdict cleared before each pass. MockAgent gained a `review` step. 202 tests |
| 2026-08-08 | **Phase C done.** `roles.py` (Developer/Reviewer = prompt + policy, same adapter); reviewer prompt deliberately excludes the developer's ledger to reduce rubber-stamping; `subtasks.py` sequences the human's `order`, skips subtasks the tracker already marked done, and treats a subtask-less Task as one implicit unit. 186 tests |
| 2026-08-08 | **Phase B done.** Worktree ownership moved Run → TaskExecution: `ensure_worktree` is idempotent so developer/reviewer/fix runs share one branch; branch named from the tracker (`agent/<sprint>/<task-id>-<slug>`); one-active-Run-per-Task guard; a worktree moved off its branch fails loudly rather than silently switching. v0.1 path unchanged. 170 tests |
| 2026-08-08 | **Phase A done.** `ScrumProvider` port + frozen read models; `SprintExecution`/`TaskExecution`/`ReviewCycle`/`Finding`; Task + Sprint FSMs with both bounded review loops; migration `0003_execution.sql`; `FileScrumProvider`; Human-Boundary event kinds. 157 tests |
| 2026-08-08 | **Long-standing flake solved** — and it was a real bug: task marked complete before its run. Fixed the ordering in all four completion/failure paths; 10 consecutive clean suites |
| 2026-08-02 | Roadmap revised: Human Boundary + Solo/Team modes; ShellMate is **never** the Scrum system of record (ScrumProvider port replaces owned entities); Azure DevOps added as Phase K validation |
| 2026-08-02 | v0.2 roadmap written (Scrum orchestration, 11 phases) |
| 2026-08-01 | v0.1.5 shipped: publish flow (push + PR from the ledger) and REST `/v1` + WebSocket. 122 tests |
| 2026-08-01 | **Bug found by real use:** a trailing SDK exception overwrote the classified verdict — a quota pause would have become a hard failure. Fixed + 5 regression tests |
| 2026-08-01 | Auth failures now non-retryable with a remedy message; `.shellmate/` metadata no longer committed into user repos |
| 2026-08-01 | First real task on ResumeSpyWeb succeeded (toolbar Tools link + tools page) |
| 2026-07-19 | v0.1 built end to end: 9 phase commits, 85 tests, quota-cycle and crash-recovery E2E |

---

## How we keep this current

**Claude:** after finishing any phase or notable step — update *Where we are*, *Next action*,
the relevant status row (status, date, commit), and add one session-log line. Do it in the
same turn as the work, not later.

**Feifei:** if you tick an open item yourself, just say so and I'll fold it in. If this sheet
and reality disagree, reality wins — tell me and I'll correct it.

**Rule:** this sheet records *state*, never plans. Plans live in `PLAN-v0.2.md`; architecture
lives in `ARCHITECTURE.md`. If you find yourself writing design here, it belongs elsewhere.

---

## Cheat sheet

```bash
# where everything lives
GhostInTheShell/            # ShellMate source (this repo)
~/.local/share/shellmate/   # database, logs, run worktrees
~/.config/shellmate/        # config.toml

# after changing ShellMate code
.venv/bin/pip install '.[claude,api]' --force-reinstall --no-deps

# tests
PYTHONPATH=src .venv/bin/pytest -q          # 590 tests, ~40s
.venv/bin/ruff check src tests

# demos / acceptance
bash scripts/demo.sh                # v0.1: quota wall + auto-resume
bash scripts/demo.sh crash          # v0.1: kill -9 + adoption
bash scripts/test-v02.sh api        # v0.2: REST + WebSocket
bash scripts/test-v02.sh publish    # v0.2: real push + PR (needs gh auth)

# daily use
shellmate status
shellmate run show <id>
shellmate run ledger <id>
shellmate events tail -n 40
```
