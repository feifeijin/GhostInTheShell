# ShellMate — Status Sheet

**The one file to open when you forget where we were.** Updated at the end of every step.

---

## 📍 Where we are right now

> **v0.1 + v0.1.5 shipped and working. v0.2 (Scrum Orchestration) is planned but not started.**
> Last verified: 122 tests green, ruff clean · Last commit: `d65f194`

## ▶️ Next action

> **Run the live publish test**, the only untested path in shipped code:
> ```bash
> cd /Users/ws/Documents/DotCore/GhostInTheShell
> gh auth login            # if needed
> bash scripts/test-v02.sh publish
> ```
> Then either start **Phase A** of PLAN-v0.2.md, or close out the open items below.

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

### v0.2 — Scrum Orchestration · 0 / 11 phases

| Phase | What | Status | Date | Commit | Notes |
|---|---|---|---|---|---|
| A | Provider port, execution store, FSMs | ⬜ | | | Redesigned: no ShellMate-owned Scrum entities |
| B | Task-owned branch & worktree | ⬜ | | | **Highest technical risk** — refactors v0.1 |
| C | Roles + Developer agent | ⬜ | | | |
| D | Reviewer agent + bounded review loop | ⬜ | | | |
| E | VcsProvider + PR feedback loop | ⬜ | | | Extends existing GitHub adapter |
| F | Sprint Orchestrator | ⬜ | | | |
| G | Human Boundary surfaces | ⬜ | | | Escalation, Solo/Team modes |
| H | Sprint artifacts (Demo + Retro) | ⬜ | | | |
| I | Sprint acceptance test | ⬜ | | | **This is the definition of done** |
| J | Docs + ADRs + verification | ⬜ | | | |
| K | Azure DevOps enterprise validation | ⬜ | | | First real Sprint |

---

## Open items

Things that are genuinely unfinished. Tick or delete as they're dealt with.

| # | Item | Why it matters | Owner |
|---|---|---|---|
| 1 | ⬜ Live publish test never run to completion | Push + PR has only been proven against a fake provider | Feifei |
| 2 | ⬜ Delete leftover branch `shellmate/run_291af9eef3` in ResumeSpyWeb | Empty branch from the failed auth run | Feifei |
| 3 | ⬜ Delete throwaway repo `feifeijin/shellmate-publish-test` | After inspecting its PR | Feifei |
| 4 | ⬜ Unreproduced flaky test (1 failure in ~12 runs, name never captured) | Unknown flake in the suite; send me the `FAILED` line if it reappears | Claude |
| 5 | ⬜ `.git/*.lock` files in the repo may need `rm .git/*.lock` on macOS | Sandbox artefact from my side | Feifei |

## Deferred ideas (v0.3 candidates)

Discovered during real use; not scheduled yet.

- `shellmate run archive <id>` — remove worktree + branch for a terminal run, refusing if unmerged
- `--base <branch>` — start a run from a previous run's branch instead of HEAD
- `task show / edit / cancel` — a queued task currently can't be changed or removed
- Honest cost display — tokens primary, `$` as a parenthetical estimate
- `task from-issue <n>` — pull title/body from the tracker, auto-append "Fixes #n"

---

## Session log

Newest first. One line per working session — what changed, and what it cost us to learn.

| Date | What happened |
|---|---|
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
PYTHONPATH=src .venv/bin/pytest -q          # 122 tests, ~6s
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
