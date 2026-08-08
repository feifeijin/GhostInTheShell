# ShellMate

> 📍 **[STATUS.md](STATUS.md)** — where the project is right now and what's next.
> Plans: [PLAN-v0.2.md](PLAN-v0.2.md) (active) · [PLAN.md](PLAN.md) (v0.1, done) ·
> [ARCHITECTURE.md](ARCHITECTURE.md)

**A self-hosted execution and orchestration plane for coding agents.** ShellMate
keeps long-running, agent-driven development alive across quota windows, crashes
and human absence — for many projects and (eventually) many agent vendors — and
stops, deliberately, wherever the next step is genuinely yours.

You queue tasks; ShellMate dispatches them to agents in isolated git worktrees,
checkpoints relentlessly (commit + session id + a task ledger that outlives any
context window), waits out quota walls, resumes automatically, verifies results
through your gates, and pings you on Telegram when it matters.

```
task → worktree → agent session → [quota wall → checkpoint → wait → resume]* → gates → branch + ✅
```

**Or hand it a whole sprint.** Plan in your own tracker; ShellMate executes it —
code, AI review, fixes, pull requests — and reports what it did and how often it
needed you:

```
sprint.yaml → task → branch → developer → reviewer → fix → PR → your merge button
```

It is **never** the system of record: sprint, priority, scope and acceptance
criteria stay in your tracker, and there is no table for ShellMate to write them
to. In Team Mode it drafts replies to your colleagues and never sends them, and
cannot merge under any configuration. See [docs/SPRINTS.md](docs/SPRINTS.md).

## Why

Claude Code hard-stops when your 5-hour or weekly limit hits. Work dies until a
human types "continue" — at 3 a.m. Single-session retry hacks exist; session
multiplexers exist; phone mirrors exist. What didn't exist: a **self-hosted,
agent-agnostic control plane** that supervises the whole lifecycle unattended
and exposes it all as an API. See [ARCHITECTURE.md](ARCHITECTURE.md) for the
full design (and for what this project deliberately is not).

## Quickstart

```bash
uv tool install '.[claude]'     # from a clone; pipx works too
shellmate init
shellmate project add ~/code/myproject --gate "pytest -q"
shellmate task submit myproject "Refactor the ingest pipeline for streaming"
shellmate daemon run            # or install deploy/shellmate.service
```

Try the no-credentials demo first: [docs/demo.md](docs/demo.md). Server + Telegram
setup: [docs/deploy.md](docs/deploy.md).

## Your projects stay yours

ShellMate asks one thing of a project: that it is a git repo with at least one
commit. Nothing else. Any language, any build system, any layout — no config file
in your repo, no files added to your commits (its bookkeeping is excluded from
every checkpoint), no runtime installed alongside your code. Verification gates
are just shell commands you name: `go test ./...`, `cargo test`, `make check`,
`npm test`. Uninstalling a run is `git branch -D`.

## What's in v0.1

- Task queue across multiple projects; priority dispatch with a concurrency cap
- Claude Code adapter on the Agent SDK (structured events, native `--resume`,
  rate-limit detection with reset timestamps) + a scriptable mock agent
- Quota-aware waiting: checkpoint → observe reset → resume with jitter
- Git worktree per run; autosave checkpoints; `.shellmate/LEDGER.md` as the
  durable resume mechanism (works even on a fresh session)
- Verification gates before completion, with bounded fix-it feedback loops
- Budgets (cost/token caps), retry policy, full append-only event log
- Telegram notifications + steering (`status`, `pause`, `resume`, `cancel`,
  `answer`) behind a hard chat-id allowlist; same commands in the CLI
- Crash-safe by construction: daemon restarts adopt in-flight runs

## What's in v0.2

- **Publishing** — when gates pass, push the branch and open a GitHub PR whose body
  is the run's ledger. Opt-in per project; stores no credentials (uses your `git`
  and `gh` logins); idempotent, so a retry updates the PR instead of duplicating it;
  never merges — that stays yours.
- **REST /v1 + WebSocket** — submit tasks and steer runs from your own products or a
  webhook. Loopback by default; refuses to bind publicly without a token.

**Not yet (deliberately):** CI feedback loop and chat-submitted tasks (v0.3),
approvals with interactive buttons (v0.3), second agent + second channel (v0.5),
web dashboard (v0.5), out-of-process plugin protocol (v1.0). Roadmap:
ARCHITECTURE.md §10.

## Terms-of-service stance

ShellMate resumes your own sessions when your own quota resets — automation of a
subscription you pay for. It does not and will not support multi-account
rotation or limit evasion.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q          # 85 tests, ~2s; includes full quota-cycle E2E
.venv/bin/ruff check src tests
```

Architecture rules that CI should hold: `core/` imports no I/O; adapters import
ports, never each other; every agent adapter passes `tests/contract/`.

License: Apache-2.0.
