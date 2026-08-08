# ShellMate v0.1 — Implementation Plan (COMPLETE — historical record)

> **Status: delivered.** All 45 tasks below are done, plus a follow-on increment
> (publishing + REST API) recorded in ARCHITECTURE.md §10. The product direction has
> since changed: v0.1 is now positioned as the **Agent Control Plane foundation**, and
> the next phase is Scrum orchestration built on top of it.
>
> **The active plan is [PLAN-v0.2.md](PLAN-v0.2.md).** This file is kept unchanged as
> the record of how the runtime was built.


**Scope:** the MVP defined in ARCHITECTURE.md §10 — *"an unattended run crossing quota windows ends with a reviewable branch and a notification trail, zero manual input."*
**Method:** small tasks, phase by phase; tests at every phase boundary; git commit per phase.

**Deliberate v0.1 deviations (per roadmap):** no REST API yet — the CLI mutates *desired state* directly in the SQLite store and the daemon reconciles (purest form of the control-plane pattern; REST arrives in v0.2). No VcsProvider (PR creation is v0.2). Codex/PTY substrate is v0.5. A **MockAgent** adapter ships in v0.1 as the contract-test workhorse and lets the full quota cycle be tested in seconds without burning real quota.

**Environment note:** code targets Python ≥3.10 (no 3.11+-only syntax) so it runs on stock Ubuntu 22 as well as 3.12.

---

## Phase 0 — Scaffold
- [x] 0.1 `pyproject.toml` (PEP 621, uv-compatible): deps `pydantic`, `aiosqlite`, `typer`, `httpx`; dev `pytest`, `pytest-asyncio`, `ruff`; optional extra `claude` → `claude-agent-sdk`
- [x] 0.2 Package skeleton `src/shellmate/{core,services,adapters,sessions,cli}` + `tests/`
- [x] 0.3 `git init`, `.gitignore`, initial commit (ARCHITECTURE.md as ADR-0001 pointer in `docs/adr/`)
- [x] 0.4 Sandbox env: venv, editable install, `pytest` smoke run

## Phase 1 — Domain core (pure, no I/O)
- [x] 1.1 `core/events.py` — `AgentEvent` envelope + taxonomy (session.started/ended, output, tool.use, usage, limit.reached, question, permission.request, progress, done, error) + `PlatformEvent` for the persisted log. **The frozen schema.**
- [x] 1.2 `core/models.py` — `Project`, `Task`, `Run`, `Checkpoint`, enums (`RunState`, `DesiredState`), budgets/usage
- [x] 1.3 `core/fsm.py` — legal transition table + `transition()` guard, terminal/wait state sets
- [x] 1.4 `core/ports.py` — `AgentAdapter`/`AgentSession`, `Channel`, `StateStore` Protocols; `AgentCapability` flags
- [x] 1.5 `core/policy.py` — retry, budget, gate policies with defaults
- [x] 1.6 Tests: every legal/illegal FSM transition; event round-trip serialization

## Phase 2 — State store (SQLite, WAL)
- [x] 2.1 Migration runner + `0001_init.sql` (projects, tasks, runs, events, checkpoints, quota_windows)
- [x] 2.2 `adapters/store/sqlite.py` implementing the `StateStore` port (aiosqlite; WAL; short transactions)
- [x] 2.3 Tests: CRUD, queue ordering (priority/created), append-only events, migration idempotency

## Phase 3 — Event bus + telemetry
- [x] 3.1 `services/bus.py` — typed async pub/sub; **persist-then-publish** (store append before fan-out); bounded subscriber queues
- [x] 3.2 Structured JSON logging setup (`services/logsetup.py`)
- [x] 3.3 Tests: fan-out, slow-subscriber back-pressure, persistence ordering

## Phase 4 — Agent adapters
- [x] 4.1 `adapters/agents/mock.py` — scripted scenarios (output→usage→limit→resume→done, questions, errors); resumable via checkpoint state
- [x] 4.2 `tests/contract/test_agent_contract.py` — the port contract suite, run against MockAgent (later: every adapter)
- [x] 4.3 Verify current `claude-agent-sdk` Python API against docs
- [x] 4.4 `adapters/agents/claude_code.py` — SDK client: start/resume by session id, cwd=worktree, event normalization (Assistant/ToolUse/Result → taxonomy), usage + limit detection, ledger-aware system prompt append; lazy SDK import so the platform runs without it
- [x] 4.5 Transcript capture to `data_dir/transcripts/<run>.jsonl`

## Phase 5 — Workspace, ledger, checkpoints
- [x] 5.1 `services/workspace.py` — project registration checks; **git worktree per run** (`shellmate/run-<id>` branch); autosave commits; diffstat
- [x] 5.2 `services/ledger.py` — `LEDGER.md` in worktree (goal/constraints/plan/progress/next); initial render from task; append transition log; parse-back for resume prompts
- [x] 5.3 `services/checkpoint.py` — checkpoint = autosave commit + session id + ledger snapshot → store; `resume_context()` builder (native session id or ledger re-prompt)
- [x] 5.4 Tests with throwaway git repos

## Phase 6 — Control plane (the heart)
- [x] 6.1 `services/quota.py` — record `limit.reached` observations, compute `resume_at` (reset_at from event, else provider default window), jitter
- [x] 6.2 `services/scheduler.py` — dispatch loop: concurrency semaphore, priority pick, spawn supervisors; wake sleeping runs when `resume_at` passes
- [x] 6.3 `services/supervisor.py` — per-run reconciliation loop: PREPARING→RUNNING; event handling (usage/budget, limit→checkpoint→WAITING_QUOTA, question→WAITING_INPUT, error→retry policy); wait-state watcher honoring `desired_state` (pause/resume/cancel from CLI/Telegram); resume via native session or ledger
- [x] 6.4 `services/gates.py` — FINALIZING: run configured gate commands in worktree; bounded fail→feedback→retry loop; final commit
- [x] 6.5 Adoption: on daemon start, rebuild supervisors for all non-terminal runs from store + checkpoints
- [x] 6.6 `services/notify.py` — event→notification routing, dedup, run summaries (state, diffstat, cost)
- [x] 6.7 Tests: supervisor happy path, quota cycle, budget kill, retry, adoption (all against MockAgent, seconds-fast)

## Phase 7 — Interfaces
- [x] 7.1 `adapters/channels/console.py` — log-based channel for dev/tests
- [x] 7.2 `adapters/channels/telegram.py` — outbound sendMessage; inbound long-poll (`/status`, `/pause`, `/resume`, `/answer`, `/cancel`); **chat-id allowlist**; plain-text rendering
- [x] 7.3 `services/config.py` — TOML config (`~/.config/shellmate/config.toml`, env override), pydantic-validated; data dir layout
- [x] 7.4 `cli/` (typer) — `init`, `project add/list`, `task submit/list/show`, `run pause/resume/cancel/answer`, `events tail`, `daemon run`
- [x] 7.5 `daemon.py` — composition root: config→store→bus→registries→scheduler→adoption; SIGTERM = checkpoint all, clean stop

## Phase 8 — End-to-end + deploy
- [x] 8.1 E2E test: submit → mock run → fake quota wall → checkpoint → wait → auto-resume → gates → COMPLETED; assert branch, checkpoints, event trail, notifications
- [x] 8.2 E2E crash test: stop daemon mid-run, restart, adoption resumes from checkpoint to COMPLETED
- [x] 8.3 `deploy/shellmate.service` (systemd) + `docs/deploy.md` (server install, Telegram setup)
- [x] 8.4 `README.md` — quickstart, config reference, v0.1 scope/limits
- [x] 8.5 Sample config + mock demo script (`docs/demo.md`)

## Phase 9 — Final verification
- [x] 9.1 Full test suite green; `ruff check` clean
- [x] 9.2 Fresh-clone smoke test in sandbox (install → init → mock task → COMPLETED)
- [x] 9.3 Walkthrough review of ARCHITECTURE.md conformance (ports, import direction, FSM); final commit

**Definition of done:** 8.1 and 8.2 pass; the mock demo reproduces the full quota cycle in under a minute; the Claude adapter is code-complete and unit-tested (live validation requires your server's Claude login, documented in deploy.md).
