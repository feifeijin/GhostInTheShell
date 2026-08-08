# ShellMate — Architecture Proposal

**Status:** Draft for review · **Date:** 2026-07-18 · **Author:** Principal Architect review requested by Feifei
**Language decision:** Python 3.12+, asyncio · **Scope:** Design only, no implementation

---

## 0. Executive Summary

ShellMate is a **self-hosted supervisory control plane for autonomous coding agents**. Its job, in one sentence: *keep long-running, agent-driven development alive across quota windows, crashes, and human absence — for many projects, many tasks, and eventually many agent vendors — while keeping the human reachable at chat distance.*

The ten positions this document argues for:

1. **It is a Supervisor + Control Plane, not a Runtime and not an Orchestrator-of-LLM-calls.** Agents bring their own runtime. ShellMate manages agents-as-processes, not agents-as-code.
2. **Steal one pattern from Kubernetes: the reconciliation loop.** Desired state in a database, a controller per run that reconciles observed agent state against it. This single pattern gives you crash-safety, resume, and adoption of orphaned sessions almost for free.
3. **Modular monolith, single daemon, single repo.** Microservices for a single-user tool on one server is self-sabotage.
4. **Hexagonal architecture (ports and adapters), but adapters live in-tree until v1.0.** Your plugin instinct is right; your timing would be wrong. Freeze the *event schema* early; delay the *plugin protocol* until a third real adapter exists (rule of three).
5. **The canonical `AgentEvent` schema is the most important API in the system.** Everything — supervision, notifications, dashboard, checkpoints — consumes it. Design it first.
6. **Checkpointing = git + agent session id + task ledger.** The ledger (goal / plan / progress / next steps, maintained outside the context window) is the durable resume mechanism. Native `--resume` is only an optimization. Context windows are cache, not state.
7. **SQLite in WAL mode, one writer, events table append-only.** PostgreSQL and Redis are SaaS-era problems. Files for transcripts and logs, DB for state and events.
8. **In-process event bus with a persisted event log — but not Event Sourcing and not CQRS.** State tables are authoritative; events are facts for observers and audit.
9. **The #1 product risk is not architecture — it is unattended agents confidently doing the wrong work for 8 hours.** Autonomy requires verification gates (plan approval, test gates, budget caps) more than it requires resume logic.
10. **MVP is brutally narrow:** one agent (Claude Code via Agent SDK), one channel (Telegram), one server, CLI + daemon. Success metric: *an 8-hour unattended run that crosses two quota windows and ends with a reviewable branch, with zero manual intervention.*

---

## 1. Product Positioning

### 1.1 The problem, precisely

Coding agents in 2026 are interactive, session-bound, and quota-bound. Claude Code still hard-stops when the 5-hour or weekly limit is hit — no queueing, no native auto-resume (a top-requested feature, still open in the issue tracker). Work stops until a human notices, reconnects, and types "continue." The failure mode compounds across multiple projects and multiple long tasks: the human becomes the scheduler, the state store, and the pager — at 3 a.m.

The existing ecosystem attacks fragments of this:

- **Single-session retry hacks** (claude-auto-resume, claude-auto-retry): detect the limit string, sleep, send "continue." No multi-task, no multi-project, no state, no channels.
- **Parallel-session multiplexers** (claude-squad, Conductor, Vibe Kanban): great UIs for a *present* human running many sessions. No autonomy — when you leave, they stop with you.
- **Remote controls** (Happy, Omnara, Claude-Code-Remote): mirror a session to your phone. The human is still the control loop; the tool is a longer wire.
- **Vendor clouds** (Claude Code on the web, Codex Cloud): managed compute, but vendor-locked, not self-hosted, and your quota problem travels with you. Vendors have little incentive to build cross-vendor, quota-arbitraging autonomy — that is structurally *your* side of the table.

Nobody occupies the cell: **self-hosted · agent-agnostic · autonomous (human absent) · multi-project · programmable via API**. That cell is ShellMate.

### 1.2 What kind of thing is it?

Answering your taxonomy question directly:

| Candidate identity | Verdict | Reasoning |
|---|---|---|
| **Supervisor** | ✅ Core identity | It babysits long-lived agent processes: start, observe, checkpoint, wait, resume, adopt after crash. The systemd analogy. |
| **Control Plane** | ✅ Core identity | Desired state (tasks) lives in a store; controllers reconcile reality against it; everything is inspectable and drivable via API. The Kubernetes analogy. |
| **Orchestrator** | ⚠️ Only in the scheduling sense | It sequences tasks and allocates quota. It does *not* compose LLM calls into graphs — that is LangGraph's layer, inside the agent. Do not build that. |
| **Runtime** | ❌ Refuse this identity | Claude Code, Codex CLI, OpenHands each bring a runtime. The moment ShellMate hosts agent logic itself, it becomes a competitor to its own plugins and inherits vendor churn. |
| **"AI Development OS"** | ❌ As strategy, ✅ as marketing | Platforms are earned, not declared. Docker was "just" containers first. Ship the wedge; let the OS emerge. |

**Positioning statement:** *ShellMate is the operations layer for coding agents you already pay for — a self-hosted control plane that keeps them working while you sleep, routes their questions to whatever chat app you live in, and exposes every capability as an API your own products can call.*

### 1.3 Who uses it

1. **You, now:** a developer running agents on a remote Linux server 24/7 against a subscription quota, juggling several projects.
2. **Your products, soon:** ResumeSpy and Career World Engine submit tasks over the REST API and consume results (branches, PRs, artifacts). This requirement is load-bearing: it forces API-first design and rules out "fancy tmux wrapper" architectures.
3. **Others like you, later:** the growing population of "agent operators" — people whose bottleneck is no longer typing code but supervising fleets of agent sessions on their own hardware, on their own subscriptions.

### 1.4 The wedge and the durable value

Be honest about a strategic risk up front: **the quota-resume pain may shrink.** Anthropic could ship native auto-resume any quarter (the feature requests are numerous). If the entire product is "the retry loop," it dies to a changelog entry.

Therefore the architecture must ensure the retry loop is merely the *first exercise* of machinery whose durable value is: unified task queue across projects; agent-vendor neutrality; human-in-the-loop at chat distance (approvals, questions, steering); programmatic task submission; and an audit trail of what your agents did while you were gone. Quota-waiting is one `WAITING_*` state among several. That framing is baked into the state machine in §5.

---

## 2. Architecture

### 2.1 System context

```mermaid
flowchart LR
    U["Feifei<br/>phone / laptop"]
    RS["ResumeSpy"]
    CWE["Career World Engine"]
    CH["Telegram · Discord · Email"]

    subgraph SRV["Your Linux server"]
        subgraph SM["ShellMate daemon"]
            API["REST + WebSocket API"]
            CORE["Control plane core"]
            SESS["Session plane"]
        end
        A1["Claude Code process"]
        A2["Codex CLI process"]
        WT["Git worktrees<br/>per run"]
    end

    GH["GitHub / GitLab"]

    U -- "chat" --> CH
    CH -- "channel adapters" --> CORE
    U -- "CLI / Web UI" --> API
    RS -- "submit tasks" --> API
    CWE -- "submit tasks" --> API
    SESS -- "spawn / attach / observe" --> A1
    SESS -- "spawn / attach / observe" --> A2
    A1 --- WT
    A2 --- WT
    CORE -- "push branches, open PRs" --> GH
```

### 2.2 The three planes

**Control plane** — the brain. Holds desired state (projects, tasks, policies), runs the scheduler and the per-run supervisors, exposes the API, emits and persists events. Pure asyncio, no direct terminal I/O.

**Session plane** — the hands. Where agent processes actually live. Two substrates, selected per adapter capability: (a) **SDK/headless sessions** — structured, machine-readable, preferred (Claude Agent SDK exposes streaming events, session resume/fork, hooks, usage data); (b) **PTY/tmux sessions** — the universal fallback for any interactive CLI, with the killer property that *you can always `tmux attach` and watch or intervene live*. Trust in an autonomous system comes from a glass cockpit, not a black box.

**Interaction plane** — the voice. Channel adapters (Telegram first) that render events outward (notifications, approval prompts, digests) and normalize commands inward (`/status`, `/approve`, `/pause`, replies to agent questions), plus the REST/WS API and CLI, which are just privileged channels.

### 2.3 Layered view (hexagonal)

```mermaid
flowchart TB
    subgraph L4["Interface layer"]
        CLI2["CLI"] --- REST["REST + WS API"] --- TGA["Channel adapters"]
    end
    subgraph L3["Application services"]
        TS["Task Service"] --- APS["Approval Service"] --- NR["Notification Router"] --- QT["Quota Tracker"]
    end
    subgraph L2["Domain core — no I/O imports"]
        FSM["Run state machine"] --- SCH["Scheduler"] --- SUP["Supervisor controllers"] --- CKPT["Checkpointer"]
    end
    subgraph L1["Ports — Python Protocols"]
        PA["AgentAdapter"] --- PC["Channel"] --- PV["VcsProvider"] --- PS["StateStore"]
    end
    subgraph L0["Adapters"]
        AC["Claude Code (SDK)"] --- AX["Codex CLI (PTY)"] --- AT["Telegram"] --- AGH["GitHub"] --- ASQ["SQLite"]
    end
    L4 --> L3 --> L2 --> L1 --> L0
    EB["Event Bus + persisted event log"]
    L2 -. "facts" .-> EB
    EB -. "fan-out" .-> L3
```

Import direction is law: the domain core imports nothing from outer layers; adapters import ports, never each other. This is what makes "every dependency replaceable" real rather than aspirational — replaceability comes from the discipline of the boundary, not from a plugin framework.

### 2.4 The reconciliation loop — the central mechanism

Each active run gets a **Supervisor**: an asyncio task implementing a control loop.

1. Read the run's desired state (task spec, policy, budget) and current state (FSM state, session handle) from the store.
2. Observe the agent through the adapter's normalized event stream.
3. On each significant event, execute the FSM transition inside a DB transaction, emit the fact to the event bus, and act: checkpoint, notify, wait, resume, escalate, finalize.
4. On daemon restart, supervisors are rebuilt *from the store* and attempt to **adopt** still-living sessions (tmux session survives the daemon; SDK sessions resume by id). Orphan adoption is what separates a control plane from a script.

This is deliberately the Kubernetes controller pattern shrunk to one process: no polling of a cluster, just a store, a loop, and idempotent transitions. Every hard problem in your feature list — quota wait, crash recovery, human approval, pause/resume — becomes *just another state* this loop drives through.

---

## 3. Core Modules

Fewer modules than your list, on purpose. A module earns existence by having state, policy, or a lifecycle of its own; otherwise it is a function inside another module. Merges are noted and justified.

| Module | Owns | Why it must exist |
|---|---|---|
| **State Store** | SQLite access, migrations, repository objects, transactions | Single writer to truth. Every other module's crash-safety depends on it. Port (`StateStore`) so PostgreSQL can replace it in the SaaS era. |
| **Event Bus** | In-process pub/sub, append of every event to the `events` log | Decouples fact-producers (supervisors) from fact-consumers (notifier, metrics, WS). The audit trail and the dashboard timeline fall out of it. |
| **Task Service** | Task CRUD, the queue (a table, not a broker), priorities, dependencies | Tasks are the unit of user intent. The queue is state, not infrastructure. |
| **Scheduler** | Dispatch decisions: which queued run starts, when, on which agent; concurrency caps; **quota calendar** (known reset times, observed windows); resume timers with jitter | Turns "wait for quota" from a blocking sleep into a first-class scheduling decision alongside priorities and budgets. |
| **Supervisor** | One controller per active run; the FSM; adoption on restart | The reconciliation loop of §2.4. The heart. |
| **Session Manager** | Session substrates: spawn/attach/kill for tmux and SDK sessions; transcript capture to files | Isolates "how processes live" from "what they mean." tmux quirks never leak upward. |
| **Agent Registry** | Loaded agent adapters, their capability declarations, health | The seam where Claude Code becomes "just one plugin." |
| **Quota Tracker** | Usage accounting per provider/account; limit observations; reset predictions | Distinct from Scheduler because it *learns* (observed resets, burn rates) while Scheduler *decides*. Feeds cost monitoring later. |
| **Checkpointer** | Checkpoint records: git ref + agent session id + task ledger snapshot + env manifest | Resume correctness is a product guarantee; it deserves a named owner and its own tests. |
| **Workspace Manager** | Project registrations; **git worktree per run**; autosave commits on checkpoint; branch hygiene | Two agents on one project must not share a working tree. Worktrees are the proven isolation pattern (claude-squad, Conductor). Hosting-provider actions (PRs) go through the `VcsProvider` port. |
| **Approval Service** | Pending approvals, policy (what needs approval), timeouts, escalation | Human-in-the-loop is a workflow with state, not a notification. |
| **Notification Router** | Event → channel routing rules, per-channel rendering tiers, digests, dedup | Channels are dumb pipes; routing intelligence is core and channel-agnostic. |
| **API Gateway** | REST + WebSocket (FastAPI); authn; the CLI is a thin client of this | The contract that makes ResumeSpy/CWE first-class users and the future Web UI possible without touching the core. |
| **Config** | Layered config: defaults → file → env → per-project; validated with pydantic | Boring, but plugin declarations and policies live here; must be versioned and validated. |
| **Telemetry** | Structured logging (JSON), `/metrics` later | Observability of the observer. Kept thin: log files + event log cover v0.x; Prometheus is a v0.5+ concern. |

**Deliberate non-modules:** *Project Manager* (a table plus Workspace Manager behavior — no independent lifecycle); *Plugin Manager* (in v0.x it is the adapter registries — agents, channels, VCS — plus Python entry-point discovery; it becomes a real subsystem only when out-of-process plugins arrive in v1.0); *Session persistence* (a property of Checkpointer + Session Manager, not a module); *Dashboard* (a client of the API, never a peer of the core).

---

## 4. Plugin System

### 4.1 The contract comes before the mechanism

A plugin system has two halves: the **contract** (what a plugin must say and understand) and the **mechanism** (how its code is loaded). Most plugin architectures fail by obsessing over the mechanism and improvising the contract. Invert that.

**The contract is the canonical event schema.** Every agent adapter, regardless of vendor, must translate its agent's behavior into `AgentEvent`s:

| Event | Meaning | Minimum payload |
|---|---|---|
| `session.started` / `session.ended` | Lifecycle | session id, resumable? |
| `output` | Agent produced text/progress | text, stream tag |
| `tool.use` | Agent ran a tool/command | tool, summary, risk class |
| `usage` | Tokens/cost consumed | tokens in/out, est. cost |
| `limit.reached` | Quota exhausted | provider, window kind, `reset_at` if known |
| `question` | Agent needs human input | prompt text, options if structured |
| `permission.request` | Agent wants to do something gated | action, risk class |
| `task.progress` | Ledger-relevant progress marker | summary |
| `done` / `error` | Terminal outcome | result summary / error class |

This schema is **the** API. Freeze it early, version it additively, and let everything else churn.

### 4.2 Agent plugins (`AgentAdapter` port)

An agent adapter implements a small verb set — `start(task_context) → session`, `resume(session|ledger) → session`, `send(input)`, `stop()`, `health()` — plus an async iterator of `AgentEvent`s, plus a **capability declaration**:

- `STRUCTURED_EVENTS` — speaks JSON (Claude via Agent SDK / `stream-json`) vs. PTY text to be parsed
- `NATIVE_RESUME` — can reopen a session by id (`claude --resume`) vs. ledger-re-prompt only
- `REPORTS_USAGE`, `DETECTS_LIMIT` — emits usage/limit signals vs. core must infer from patterns/exit codes
- `INTERACTIVE_PTY` — supports live human attach via tmux
- `PERMISSION_HOOKS` — supports pre-tool-use gating (Claude hooks) vs. trust-or-don't-run

The core degrades per capability rather than assuming the best agent. This is how one codebase honestly supports both a rich SDK-driven Claude adapter and a dumb PTY-scraped CLI on day one. Concretely: the **Claude adapter** should be built on the Agent SDK (Python) — structured events, session resume, hooks for permission gating, usage reporting — with regex-on-PTY only as the fallback of last resort, because limit-message scraping is the most fragile joint in the whole system. The **Codex adapter** (v0.5) will exercise the PTY path and force honesty about the abstraction.

### 4.3 Communication plugins (`Channel` port)

Two directions, deliberately asymmetric:

- **Outbound:** `render(event_or_digest, tier)` where the channel declares a rendering tier — `TEXT` (email), `MARKDOWN` (Telegram/Discord), `INTERACTIVE` (buttons for approve/deny). The Notification Router picks what to send; channels only format and deliver. A channel is ~200 lines.
- **Inbound:** channels normalize messages into platform commands (`approve <id>`, `answer <run> <text>`, `status`, `pause`) with a **channel-identity → platform-user mapping and an allowlist**. Inbound chat is a remote-code-execution surface by construction (§12); commands are a closed, parameterized set — never free-form shell.

### 4.4 Git plugins — mostly not a plugin

Contrarian position: git operations (worktrees, autosave commits, branches) are **core Workspace Manager behavior**, because checkpoint correctness depends on them and they are vendor-neutral. Only **hosting providers** (open PR, comment, CI status) go behind the `VcsProvider` port — GitHub first, GitLab/Gitea later. Making "git" wholesale pluggable would put your durability guarantee at the mercy of the weakest plugin.

### 4.5 Loading mechanism: two phases

- **Phase 1 (v0.x): in-process Python plugins.** Adapters are classes implementing the port Protocols, discovered via `importlib.metadata` entry points (`shellmate.agents`, `shellmate.channels`, `shellmate.vcs`), shipped in-tree. Cheap, debuggable, refactorable — which matters most while the contract is still learning what it needs to be.
- **Phase 2 (v1.0): out-of-process plugins.** Subprocess + JSON-RPC over stdio — the LSP / Terraform-provider / hashicorp go-plugin lineage. Handshake declares protocol version + capabilities; crash isolation for free; third parties can write plugins in any language; the event schema is already wire-shaped because it was designed as data, not as Python objects.

**Do not build Phase 2 first.** With N=1 real adapter, a wire protocol freezes today's misunderstandings into a compatibility promise. The rule of three: extract the protocol after Claude, Codex, and one more adapter have knocked the corners off the port.

---

## 5. Agent Lifecycle

### 5.1 Run state machine

A **Task** is user intent ("implement X on project Y"). A **Run** is one supervised attempt, possibly spanning many agent sessions. Sessions are cattle; the run — via its checkpoints and ledger — is the pet.

```mermaid
stateDiagram-v2
    [*] --> QUEUED : task accepted
    QUEUED --> PREPARING : scheduler dispatches
    PREPARING --> RUNNING : worktree + session ready
    RUNNING --> WAITING_QUOTA : limit.reached
    RUNNING --> WAITING_APPROVAL : permission.request
    RUNNING --> WAITING_INPUT : question
    RUNNING --> PAUSED : human pause
    WAITING_QUOTA --> RESUMING : reset time + quota confirmed
    WAITING_APPROVAL --> RESUMING : approved
    WAITING_APPROVAL --> CANCELLED : denied / timeout policy
    WAITING_INPUT --> RESUMING : answer received
    PAUSED --> RESUMING : human resume
    RESUMING --> RUNNING : session live again
    RUNNING --> FINALIZING : done
    FINALIZING --> COMPLETED : gates pass, branch/PR published
    FINALIZING --> RUNNING : gates fail → feedback loop (bounded)
    RUNNING --> FAILED : fatal error / budget exceeded
    FAILED --> QUEUED : retry policy
    COMPLETED --> [*]
    CANCELLED --> [*]
```

Two structural points. First, **`WAITING_QUOTA` is just one wait state** — the same machinery serves approvals, questions, and pauses, which is what makes the platform more than a retry loop (§1.4). Second, **`FINALIZING` contains verification gates** (tests pass, lint, diff sanity, budget report) with a bounded feedback loop back to `RUNNING` — this is the architectural answer to the "confidently wrong for 8 hours" risk.

Crash recovery is a parallel entry path: on daemon start, every run marked active in the store enters **ADOPTING** — reattach the tmux session or SDK session if alive, else fall back to checkpoint resume. The daemon dying must never lose a run.

### 5.2 Checkpoints: three layers, one rule

| Layer | Content | Restores |
|---|---|---|
| **Repository** | Autosave commit on a run branch in the run's worktree | The actual work |
| **Agent session** | Provider session id (if `NATIVE_RESUME`) | The conversation context — an *optimization* |
| **Task ledger** | Goal, constraints, plan, done-list, next steps, open questions — a structured doc maintained per run, updated at every checkpoint | The *intent*, independent of any vendor or context window |

The rule: **a run must be resumable from repository + ledger alone**, on a fresh session, even on a *different agent*. Context windows rot, session ids expire, vendors change flags; git and the ledger are yours. Checkpoints are taken on every wait transition, on a timer during long `RUNNING` stretches, and before `FINALIZING`.

### 5.3 The quota cycle, end to end

```mermaid
sequenceDiagram
    participant AG as Claude Code session
    participant AD as Claude adapter
    participant SUP as Supervisor
    participant CK as Checkpointer
    participant SCH as Scheduler
    participant TG as Telegram

    AG->>AD: limit hit (SDK error / message)
    AD->>SUP: AgentEvent limit.reached (reset_at 03:00)
    SUP->>CK: checkpoint(run) — commit WIP, save session id, update ledger
    SUP->>SUP: FSM → WAITING_QUOTA
    SUP->>TG: "Run #42 paused: quota. Resumes ~03:00. 3 files changed, tests green."
    SUP->>SCH: request resume at reset_at + jitter
    Note over SCH: 03:02 — timer fires, quota probe confirms capacity
    SCH->>SUP: dispatch resume
    SUP->>AD: resume(session id)
    alt native resume works
        AD->>AG: claude --resume … "continue per ledger"
    else session dead / context rotten
        AD->>AG: fresh session, prompt = task ledger
    end
    SUP->>SUP: FSM → RUNNING
    SUP->>TG: "Run #42 resumed."
```

Details that matter: resume with **jitter** (everyone's window resets on the hour; don't stampede); **probe before commit** (a cheap call confirms quota really is back before burning the resume attempt); **prefer scheduling around known windows** — the Quota Tracker learns reset rhythms and burn rate, so the Scheduler can drain gracefully (checkpoint proactively at ~90% burn) instead of slamming into the wall mid-edit.

---

## 6. Project Structure

**Verdict: modular monolith in a monorepo.** One Python package, one daemon process, boundaries enforced by import rules rather than network calls.

| Option | Verdict | Why |
|---|---|---|
| Microservices | ❌ | You'd pay distributed-systems tax (serialization, partial failure, deploy orchestration) to serve one user on one server. Every boundary would be a guess, and network boundaries are the most expensive kind to move. |
| Multiple repos | ❌ for now | Cross-repo refactoring while the port contracts are still learning is agony. Split adapters out only when the v1.0 plugin protocol gives them a stable wire to stand on. |
| Modular monolith | ✅ | Monolith deployment economics, microservice discipline. The hexagonal boundary (§2.3) gives you the future option to extract; options are cheap, commitments are not. |

```
shellmate/
├── pyproject.toml               # uv-managed; entry points for plugins
├── src/shellmate/
│   ├── core/                    # DOMAIN — pure: no I/O, no adapter imports
│   │   ├── models.py            # Task, Run, Project, Checkpoint, Approval (pydantic)
│   │   ├── events.py            # AgentEvent + platform event taxonomy — THE schema
│   │   ├── fsm.py               # run state machine, legal transitions
│   │   ├── ports.py             # AgentAdapter, Channel, VcsProvider, StateStore Protocols
│   │   └── policy.py            # budgets, approval rules, retry/gate policies
│   ├── services/                # APPLICATION — task, scheduler, supervisor, checkpointer,
│   │   └── …                    #   workspace, approvals, notifications, quota
│   ├── adapters/
│   │   ├── agents/claude_code/  # Agent SDK integration
│   │   ├── agents/codex_cli/    # v0.5 — PTY path
│   │   ├── channels/telegram/
│   │   ├── vcs/github/
│   │   └── store/sqlite/        # migrations live here
│   ├── sessions/                # tmux + SDK session substrates, transcript capture
│   ├── api/                     # FastAPI app: REST /v1, WebSocket /v1/events
│   ├── cli/                     # thin client of the API (typer)
│   └── daemon.py                # composition root: wiring, lifecycle, adoption
├── tests/
│   ├── contract/                # port contract tests — every adapter must pass
│   └── …
└── docs/adr/                    # 0001-record-architecture-decisions.md, …
```

Non-negotiables: `core/` has zero I/O imports (enforce with import-linter in CI); every adapter passes the same **contract test suite** — the executable definition of each port, and the thing that keeps plugin quality honest long before a plugin protocol exists; ADRs from day one, because this document is ADR-0001-through-0010 and future-you deserves the same courtesy.

---

## 7. Persistence

**Verdict: SQLite (WAL mode) + files. PostgreSQL is a v2.0 decision. Redis is nobody's decision.**

| Store | Role | Reasoning |
|---|---|---|
| **SQLite, WAL** | All state: projects, tasks, runs, events, checkpoints, approvals, quota observations, channel identities | One writer (the daemon) + a handful of readers is SQLite's ideal case. Zero ops, trivially backed up (one file), survives crashes, and does tens of thousands of writes/sec — your event rate is a rounding error. Accessed only through the `StateStore` port. |
| **Filesystem** | Transcripts, session logs, task ledgers (also snapshotted to DB), artifacts | Big, append-heavy, human-inspectable with `less`. DB rows point to files; files never point to rows. |
| **Git** | The work itself + checkpoint commits | Already the domain's native store; don't duplicate it. |
| PostgreSQL | Later, behind the same port | Earn it with multi-node or multi-tenant reality. Migrating repository implementations is a chore; migrating an architecture that assumed Postgres semantics everywhere is a rewrite. |
| Redis | Not used | Queue = a table + `SELECT … WHERE state='QUEUED' ORDER BY priority` under one writer. Pub/sub = in-process bus. Adding a second stateful process to a single-user system buys failure modes, not features. |

Core tables: `projects`, `tasks`, `runs` (FSM state + session handle + worktree ref), `events` (append-only, the log), `checkpoints`, `approvals`, `quota_windows` (observed resets, burn rates per provider/account), `identities` (channel user ↔ platform user). Migrations are sequential, checked in, and applied on daemon start from v0.1 — retrofitting migrations onto a live store is misery.

---

## 8. Event-Driven Design

**Verdict: yes to an event bus; yes to a persisted event log; no to CQRS; no to Event Sourcing.**

The clarifying rule — **commands vs. facts**: when module A *needs* module B to do something, that is a command: a direct, typed, awaited method call (Supervisor → Checkpointer). When module A *announces what happened*, that is a fact: an event on the bus, and A must not care who listens (Notification Router, WS broadcaster, metrics, quota learner). Systems rot when commands masquerade as events — you get "emit and pray" control flow, invisible coupling, and un-debuggable causality. Use events only for genuine facts.

Mechanics: a small in-process async pub/sub (typed topics, bounded queues, back-pressure by dropping *renderings* — never facts, which are already persisted). Every event is appended to the `events` table before publication; the bus is a convenience over the log, not the source of durability.

| Pattern | Verdict | Reasoning |
|---|---|---|
| Event bus (in-proc) | ✅ | Decouples the one-to-many "something happened" fan-out; makes the dashboard timeline and audit trail free. |
| Persisted event log | ✅ | "What did my agents do at 4 a.m.?" is a core product question. The log *is* the answer. |
| CQRS | ❌ | Separate read/write models pay off at read-scale you will not have pre-SaaS. FastAPI reading the same SQLite tables the writer maintains is simpler and correct. |
| Event Sourcing | ❌ | Rebuilding state by replay means schema-versioning every event forever and reimplementing "current state" as a projection — enormous ceremony for a system whose state fits in kilobytes. State tables are authoritative; events are observational. Because every mutation already emits a fact, you retain the *option* of ES-lite later; you lose nothing now. |

---

## 9. Deployment

**Verdict for personal use: a systemd service on your existing server, installed as a uv/pipx tool. Agents run as the same user; sessions live in tmux, so they survive daemon restarts.**

- **systemd** gives you restart-on-crash, journal logging, resource limits, and start-on-boot — precisely the supervisor *for* the supervisor. The daemon's adoption path (§5.1) makes restarts boring.
- **tmux as session substrate** doubles as the escape hatch: `tmux attach` and you are watching your agent live, no ShellMate in the way. An autonomous system you can always drop into manually is one you can trust.
- **Remote access** via Tailscale (or SSH tunnel) to the API/Web UI; never expose the API port raw. Channel adapters (Telegram) are outbound-connecting, so no inbound ports are needed at all for the MVP.
- **Docker: optional, not default.** Agent CLIs want your auth state (`~/.claude`), git credentials, and project trees; a container turns each of those into mount configuration. Offer a container image for people who insist, but the native daemon is the blessed path. **Kubernetes: no** — it solves fleet problems you don't have, and its operational cost would exceed the product's.
- **Not a single binary:** that was the one real cost of choosing Python over Go. uv makes `uv tool install shellmate` acceptable; revisit packaging (PyInstaller/PyOxidizer) only if OSS adoption demands it.

**SaaS future — the daemon is the unit of federation.** The path is *not* "rewrite as microservices": it is a multi-tenant control plane (Postgres, auth, billing) that provisions **one worker VM/container per tenant running this exact daemon**, phoning home over the same REST/WS contract the CLI already uses. Coding agents want a personal, stateful, credentialed machine — a per-tenant daemon matches the domain, keeps tenant isolation at the VM boundary (where it is strong), and means the open-source artifact and the SaaS worker are the same program. This is why the API contract (§3) is load-bearing from v0.2 onward.

---

## 10. Roadmap

Each phase has a one-line success test. If a feature doesn't serve the current phase's test, it waits.

**v0.1 — MVP: "It worked while I slept."** — ✅ SHIPPED (2026-07-19)
*Test: an 8-hour unattended run crossing ≥2 quota windows ends with a reviewable branch and a Telegram trail, zero manual input.*
Daemon + SQLite + migrations; task queue via CLI; Claude Code adapter on the Agent SDK (structured events, native resume, limit detection); quota wait/resume with jitter + probe; git worktree per run + autosave checkpoints + task ledger; Telegram outbound notifications + minimal inbound (`status`, `pause`, `resume`, `answer`); systemd unit; the FSM and adoption-on-restart. *(Roughly six of the §3 modules in embryonic form — the walking skeleton is the point.)*

*Pulled forward from v0.2 and already shipped:* `FINALIZING` gates with bounded feedback loop; budget caps.
*Learned in first production use:* an agent's trailing transport error must never overwrite an
already-classified verdict (it silently converted quota pauses into hard failures); auth failures
must be non-retryable and carry a remedy; ShellMate metadata must never enter user commits.

**v0.1.5 — Ship the work: "The agent opens a PR and my CI runs it."** — ✅ SHIPPED (2026-08-01)
*Test: a task submitted over REST ends as an open GitHub PR whose body is the run's ledger, with CI green — no human between task and PR.*
REST /v1 + WebSocket events; `VcsProvider` port + GitHub adapter; the publish flow of §15.1
(`FINALIZING → PUBLISHING → COMPLETED`); ledger-derived PR bodies; human-readable branch
slugs; ledger-re-prompt resume path proven (kill a session, resume cold).

Reordering rationale: for a solo operator whose scarce resource is quota, a PR that reaches CI is
worth more than a tap-to-approve button. Approvals move to v0.3, where they share the identity
model that chat-submitted tasks require anyway.

**v0.2 — Scrum orchestration: "It ran the sprint, and only stopped where I was needed."** — ✅ SHIPPED (2026-08-08)
*Test: a sprint of ≥3 tasks — one with ordered subtasks, one failing review twice, one receiving PR feedback — runs to completion unattended, produces merge-ready PRs and a Demo Brief, survives a quota window and a daemon restart, and records every human intervention with a reason.*

The repositioning that made v0.2 worth building: ShellMate is an **execution and
orchestration plane**, not a task runner and not a project-management system. Two additions
carry it, and both are constraints rather than features.

*ShellMate is never the system of record* (ADR-0011). Sprint, Task, Subtask, priority and
acceptance criteria live in the human's tracker; ShellMate reads them through a
`ScrumProvider` port each tick and persists only *execution* records keyed by external
identity. There are no `sprints` or `subtasks` tables, so "the agent created its own work"
is structurally impossible rather than merely forbidden.

*The Human Boundary is a first-class concept* (ADR-0012). Every stop carries a reason code
and becomes an event, so "how often did this need me, and why" is a query rather than an
estimate. ShellMate drafts replies and never sends them; in Team Mode it cannot merge under
any configuration, and `VcsProvider` has no verb for posting a comment at all.

Also shipped: Task-owned branches (one Task = one branch = one PR across many Runs);
developer and reviewer roles as prompt+policy on the same adapter; a bounded local review
loop whose verdicts fail closed; the PR feedback loop with a keyword classifier chosen for
predictability over nuance; the Sprint Orchestrator as a reconciliation loop over provider
state; `shellmate needs-me`; Demo Brief and Retro Draft derived from the event log alone.

*Learned while building it:* wiring the acceptance test end to end found five real bugs no
unit test had reached — orchestrated Runs never got a supervisor, a stopped Scheduler could
never restart, the Supervisor published per-Run (a PR per subtask), the Publisher force-pushed
on first push, and the mock's scenario cursor was shared across roles. The lesson is the
usual one: integration is where the design meets the parts of reality it forgot.

**v0.3 — Close the loop: "It fixes its own red build, and I can queue work from my phone."** — ✅ CODE-COMPLETE (2026-08-08)
*Test: a pushed branch fails CI; ShellMate feeds the failure back, the agent pushes a fix, CI goes green — unattended. Separately: a task queued from Telegram by an authorised user runs to a PR.*
CI watch (§15.2) — a red build becomes an ordinary Task with `base_ref` set, deliberately
*not* a second pipeline; identity & permission model (§15.3) — three roles, with `task`
behind AUTHOR because creating work is categorically different from steering it; `task`
verb + per-project templates; Approval Service on the publish step only; `--base`;
`task show/edit/cancel`; `run archive` with a refusal that protects unmerged work; honest
cost display (tokens primary, `$` a labelled estimate).

*Still outstanding:* interactive Telegram buttons. The approval flow works today as text
commands on every surface, which is most of the value; buttons are ergonomics.

*Learned:* two of these came straight from the operator's own friction — a `$1.60` shown to
someone on a subscription who owed nothing, and a queued task that could not be changed.
The identity default had to be OPERATOR rather than OBSERVER, and the existing test suite
caught that: a channel allowlist already meant "I trust this person to steer", and quietly
revoking it on upgrade would have broken a working setup for no security gain.

**v0.5 — The agnosticism proof: "Two agents, two channels, one control plane."**
*Test: the same task spec runs under Claude Code or Codex CLI by changing one field.*
Codex CLI adapter via the PTY/tmux path (this forces the capability system to be honest); second channel (Discord or email digests); scheduler policies (priorities, per-project concurrency, quota-aware drain); cost/usage reporting; read-only web dashboard consuming the existing API; `/metrics`; **per-project isolation policy** (§15.4: `worktree | inplace | clone | container`) so dependency-heavy projects can keep a warm build cache.

**v1.0 — The platform promise: "Others can extend it without forking it."**
*Test: a third-party writes a working channel plugin against published docs, without reading core source.*
Out-of-process plugin protocol (JSON-RPC/stdio) with version + capability handshake; adapters repackaged as separately versioned plugins; REST /v1 declared stable (semver); security hardening (API tokens, channel identity allowlists, secret redaction in transcripts/logs); docs + plugin SDK + contract-test kit.

**v2.0 — Fleet era: "More machines, more tenants — same daemon."**
*Test: two worker machines serve one control plane; or: the SaaS onboards a stranger.*
Multi-node workers federated over the v1 API; Postgres store behind the existing port; RBAC/multi-user; plugin registry/marketplace; interactive dashboard. Every item here is deliberately deferred until the single-node product has earned it.

---

## 11. Existing Projects — What They Solve, What They Don't

| Project | Layer | What it solves | Why it isn't ShellMate |
|---|---|---|---|
| LangGraph, CrewAI, AutoGen, OpenAI Agents SDK | Agent *construction* frameworks | Composing LLM calls, tools, multi-agent graphs *inside* your own app | They build agents; ShellMate supervises already-built vendor agents as processes. Different layer — an agent built on these could someday be a ShellMate *plugin*. |
| Claude Agent SDK | Agent construction + embedding | The Claude Code loop as a library: sessions, hooks, streaming | It is ShellMate's best *integration surface* for the Claude adapter — a dependency, not a competitor. It manages one session; not fleets, quotas, projects, or channels. |
| OpenHands (ex-OpenDevin) | Full agent platform (own agent + runtime + cloud) | Sandboxed autonomous coding with its own agent, SDK, REST/WS server | Brings its *own* agent; its gravity is "our agent, anywhere." ShellMate is agent-neutral supervision of the CLIs you already subscribe to — OpenHands is a plausible future adapter target. |
| Temporal, Prefect | Durable workflow engines | Retry, timers, state persistence for *deterministic, replayable* code | The real alternative — addressed in §12.4. Generic engines with no notion of PTY sessions, quota windows, ledgers, or chat-distance approvals; you would build all of ShellMate's domain anyway, on top of a heavy dependency. |
| n8n | Integration automation | Webhook/node pipelines between SaaS apps | No process supervision, no sessions, no code-work semantics. Could *trigger* ShellMate tasks via REST. |
| AnythingLLM | RAG chat workspace | Private chat over documents | Unrelated layer entirely. |
| claude-squad, Conductor, Vibe Kanban, Tmux-Orchestrator | Parallel-session UIs | Running many *attended* sessions with worktree isolation | Human-present by design; no scheduler, no quota autonomy, no API. Steal their worktree pattern (§3); note Vibe Kanban's sponsor shut down in early 2026 — a caution about this niche's business models, not its utility. |
| Happy, Omnara, Claude-Code-Remote | Remote controls | Mirroring sessions to phone; push notifications; tap-to-approve | The human remains the control loop. ShellMate replaces the loop and *uses* such channels as its voice. Omnara's traction validates chat-distance demand. |
| claude-auto-resume / auto-retry scripts | Single-session hacks | Detect limit string, sleep, send "continue" | The MVP kernel, at 1% scope: one session, no state, no checkpoints, no multi-anything, breaks when the string changes. |
| Claude Code web/teleport, Codex Cloud, Cursor/Copilot background agents | Vendor clouds | Managed async coding on vendor compute | Vendor-locked by construction, not self-hosted, and they don't solve *your* quota economics. Structurally unable to be the neutral cross-vendor layer — that neutrality is ShellMate's reason to exist. |

**The gap, restated:** self-hosted ∧ agent-agnostic ∧ autonomous-while-human-absent ∧ multi-project ∧ API-programmable. Each neighbor has at most three of the five.

---

## 12. Risks and Challenged Assumptions

**12.1 Your scope is the biggest risk.** The vision list (dashboard, metrics, WS, approvals, cost, multi-everything) is a platform's *tenth* year. Every hour spent on breadth before the MVP test passes is spent building an OS for users who haven't shown up. The phased tests in §10 are the discipline mechanism — hold them.

**12.2 "Everything modular, every dependency replaceable" — partially wrong, as stated.** Abstractions built from one example encode that example's accidents (Claude's session model would quietly become the "generic" session model). The correction shipped in this design: strict ports at the boundary from day one (cheap), but *generalization* only at the rule of three (§4.5). Modularity is a discipline, not a framework — the plugin framework arrives last, not first.

**12.3 The wedge may evaporate.** Native auto-resume is among Claude Code's most-requested features; assume Anthropic ships some version of it. Mitigation is architectural (§1.4): quota-wait is one state among several, and the durable value — cross-project queueing, agent neutrality, approvals, API, audit — is what v0.2+ exists to prove. If the retry loop were the whole product, this document would recommend not building it.

**12.4 "Why not just build on Temporal?" — the strongest technical objection.** Temporal genuinely solves durable timers, retries, and crash recovery. Rejected because: (a) it wants deterministic, replayable workflow code — a PTY session with a nondeterministic LLM is exactly what it can't replay, so agent interaction gets exiled to activities and you build the supervision domain anyway; (b) it adds a multi-service operational footprint (server cluster + database + UI) to a single-user tool; (c) your durability needs (FSM + WAL SQLite + idempotent transitions) are two orders of magnitude smaller than Temporal's design point. Steal its *ideas* — durable timers, deterministic transitions — at 1/100th the weight. Revisit at SaaS scale.

**12.5 Limit detection is the most fragile joint.** Scraping "usage limit reached" strings breaks on every wording change. Mitigations: prefer the Agent SDK's structured errors (`DETECTS_LIMIT` capability); treat regex packs as *data* (updatable without release); always carry a fallback classification (unknown stall → checkpoint + notify rather than misclassify); contract tests with recorded fixtures per agent version.

**12.6 Unattended ≠ unsupervised — the real product risk.** Eight autonomous hours can produce eight hours of confident garbage, spending scarce quota on it. The architecture's answer: plan checkpoint early (agent must write the plan to the ledger; optionally require plan approval before heavy burn); `FINALIZING` gates with bounded retry; budget caps per run; morning digest designed for fast human review (diff stats, test results, ledger delta). This is why Approval Service and gates outrank the dashboard in the roadmap.

**12.7 Terms-of-service line.** Auto-resuming *your own* session when *your own* quota resets is normal automation of your subscription. Multi-**account** rotation to evade limits is a ToS violation and reputational poison for an OSS project. The Scheduler's quota policy should be explicitly designed to *not* support account rotation, and the README should say so.

**12.8 Security: you are building a remote-code-execution service on purpose.** A chat message can cause code execution on your server; a leaked bot token must not equal a shell. Mitigations, non-negotiable from v0.1: channel identity allowlist (user-id pinning), closed command set inbound (no free-form prompt injection into privileged contexts from chat until a hardening pass), API bound to localhost/Tailscale, secret redaction in transcripts and logs (agents *will* cat your .env), per-run worktrees as a blast-radius boundary. An honest limitation to document: agents themselves run with your user's privileges — sandboxing agent processes (containers, landlock) is a v1.0+ hardening track, and pretending otherwise earlier would be theater.

**12.9 Upstream churn.** Agent CLIs ship weekly; flags and messages drift. Thin adapters (translate, never orchestrate), pinned tested versions with CI canaries against latest, recorded-fixture contract tests, and the capability system as the shock absorber (a lost capability degrades behavior rather than breaking the platform).

**12.10 The simpler alternative, stated honestly.** A ~200-line script — tmux + `claude-auto-resume` + a Telegram webhook — captures perhaps 60% of today's felt pain in a weekend. Build ShellMate anyway *only if* you hold two beliefs: ResumeSpy/CWE genuinely need a task API (the script can never serve programs), and multi-project/multi-agent operation is your real trajectory (the script is single-everything). If either belief wobbles, build the script first and let it radicalize you properly — the platform will still be here.

---

## 13. Open Source Strategy

**First public release = the v0.2 cut, not v0.1.** Ship when the killer demo is honest: a repo, one config file, and a 60-second GIF — task submitted from a phone, quota wall hit, automatic resume, PR waiting in the morning. OSS launches die on setup friction; the demo must reproduce in ten minutes on a stranger's VPS.

**Intentionally postponed, publicly:** the web dashboard (the API is the product; a dashboard ages the repo fastest), all channels beyond Telegram + email digests (each channel is forever-maintenance), the plugin marketplace, multi-user/RBAC, and cloud anything. A visible "deliberately not yet" list in the README is itself a credibility signal — it tells contributors the maintainer says no.

**Stability contract:** pre-1.0, everything may break except three things — the event taxonomy (additive-only from first release), the SQLite schema (migrations always provided), and the task-spec format. At 1.0: REST /v1 under semver, and the plugin wire protocol versioned *independently* of the application (Terraform's protocol-v5/v6 precedent) with a capability handshake so old plugins degrade rather than die.

**Plugin versioning:** each plugin declares supported protocol range; the daemon refuses cleanly with an actionable message on mismatch; official adapters (`shellmate-agent-claude`, `shellmate-channel-telegram`) live in the monorepo but version independently once the protocol exists — they are the reference implementations *and* the contract-test fixtures.

**License:** Apache-2.0 (patent grant matters for infra tools; MIT acceptable). No CLA beyond DCO sign-off — CLAs suppress the drive-by adapter contributions this project's breadth depends on. The contract-test kit is the real governance tool: a plugin that passes is mergeable, whoever wrote it.

---

## 14. Final Recommendation

**Build a quota-aware supervisory control plane as a modular monolith: Python 3.12/asyncio single daemon; hexagonal core with four ports (AgentAdapter, Channel, VcsProvider, StateStore); per-run reconciliation supervisors driving an explicit FSM; SQLite-WAL state + append-only event log + in-process bus; tmux and Agent-SDK dual session substrates; git-worktree isolation with ledger-based checkpointing as the durability guarantee; Telegram and REST as the first two faces; systemd deployment; in-tree entry-point plugins now, JSON-RPC/stdio plugin protocol at v1.0.**

Why this wins on your stated criteria — maintainability, extensibility, simplicity, long-term evolution: every complex capability in your vision reduces to one of three primitives this design makes first-class — **a state in the FSM** (quota wait, approvals, pauses, questions), **a fact in the event log** (notifications, metrics, audit, dashboard), or **an adapter behind a port** (agents, channels, VCS hosts, stores). A system with three extension primitives stays comprehensible at year five; a system with a subsystem per feature does not. The Kubernetes lesson applied here is not "be distributed" — it is *reconcile declared intent against observed reality, forever, idempotently*. That loop, plus a ledger that outlives any context window, is the entire trick.

Guardrails to hold when the vision itches: the OS framing is destination, not blueprint (§12.1); nothing generalizes before the rule of three (§12.2); autonomy without verification gates is a quota furnace (§12.6); and the FSM's wait states — not the retry loop — are the product (§12.3).

**First three moves:** (1) commit this document as ADR-0001 and start the ADR habit; (2) design and freeze `core/events.py` — the AgentEvent taxonomy is the system's one truly expensive-to-change API; (3) build the walking skeleton (daemon + FSM + Claude adapter + one Telegram message) and run the 8-hour test. Everything after that is iteration inside boundaries this document has already drawn.

---

## 15. Post-v0.1 Design (added 2026-08-01, after first production use)

Four designs the MVP deliberately deferred. Recorded now while the reasoning is fresh;
none is implemented.

### 15.1 Publishing: push the branch, open the PR

**Why it belongs in the FSM, not in a script.** Publishing is network I/O that fails
transiently, must be idempotent across resumes, and must not run if the work is bad. That
makes it a state, not a step:

```
FINALIZING --gates pass--> PUBLISHING --pushed + PR open--> COMPLETED
                               |
                               +--transient failure--> PUBLISHING (retry with backoff)
                               +--fatal (auth/permission)--> FAILED (+ remedy, non-retryable)
```

**Credentials: store none.** ShellMate pushes with the operator's ambient git credentials
(SSH agent or credential helper) and creates PRs via the `gh` CLI, which carries its own
auth. If `git push` works in the operator's shell, publishing works — and a compromised
ShellMate leaks no new secret. A PAT in config is the documented fallback, never the
default. This is the same principle as the agent adapters: ShellMate holds no API keys.

**Branch naming.** `shellmate/run_b4f796c554` is right for a local scratch branch and wrong
on a PR list. Publishing renames to a slug derived from the task title —
`agent/toolbar-tools-link` — keeping the run id in the PR body for traceability. The local
branch name stays stable so adoption and checkpoints are unaffected.

**The PR body is the ledger.** Goal, plan, progress log, open questions, gate results, token
usage. The ledger was built as a resume mechanism; that it also produces a better PR
description than most humans write is a genuine dividend, and a good sign the abstraction
was the right one.

**Safety rails, all mandatory:** opt-in per project (`--publish`); never push to the default
branch; refuse to publish when gates failed; force-push only to branches ShellMate created;
on re-publish, update the existing PR rather than opening a second.

**Port shape.** `VcsProvider` (already declared in `core/ports.py`, unimplemented):
`push(branch, remote)`, `open_or_update_pr(branch, base, title, body) -> url`,
`pr_status(branch) -> checks`. GitHub first; GitLab/Gitea are then a weekend each.

### 15.2 CI feedback: the same loop, one hop further out

Local gates and remote CI answer the same question — *did this work?* — so they should share
one mechanism rather than becoming two systems. After publishing, the supervisor watches the
PR's check status:

```
PUBLISHING --> WATCHING_CI --checks green--> COMPLETED
                    |
                    +--checks red--> RUNNING (failure log as gate_feedback, bounded retries)
```

The existing `gates_may_retry` budget applies unchanged; the only new inputs are a poll (or
webhook) and a way to turn a failed check into feedback text. Note this makes `WATCHING_CI`
another **wait state** — like `WAITING_QUOTA`, it must not hold a concurrency slot, since CI
can take twenty minutes.

This is the highest-value item in the whole post-v0.1 list: it closes the loop from *task* to
*merged-ready PR* with no human in the middle, while keeping the human as the merger.

**Risk to respect:** an agent that can push and react to CI can loop. Bound it hard — max CI
feedback rounds, max total run budget, and a notification on every round so the operator sees
it happening.

### 15.3 Identity and permissions (prerequisite for chat-submitted tasks)

Today's inbound command set is deliberately closed — `status`, `pause`, `resume`, `cancel`,
`answer` — because "submit a task" means "make the agent do arbitrary things on my server",
guarded only by a chat-id allowlist. Adding submission requires a real model:

| Role | May |
|---|---|
| `viewer` | read status, runs, events |
| `operator` | + pause, resume, cancel, answer |
| `submitter` | + create tasks, on an explicitly allowed set of projects |

Identities are `(channel, native_id)` pairs mapped to a platform user and a role, stored in
the existing `identities` table. Every command already emits `command.received`; that becomes
the audit trail for who asked for what.

**Do not write a channel plugin per IM platform.** Once REST /v1 exists (v0.2), it is the
universal integration point: Discord, LINE, WeChat, Slack, Teams, n8n and Zapier all reach
ShellMate through one authenticated webhook. Native `Channel` plugins are justified only
where rich interaction pays — inline approve/deny buttons, threaded replies. Six bespoke SDK
integrations is a maintenance trap; one webhook plus a token is not.

**Usability finding from real use:** typing a fifteen-line task prompt on a phone is
miserable. Chat submission should default to **named per-project task templates**
(`/task resumespy fix-lint`) with free-form prompts as the exception.

### 15.4 Isolation policy (why worktrees, and when not)

v0.1 hard-codes one isolation strategy. The alternatives and their trade-offs:

| Strategy | Isolation | Cost | Fails when |
|---|---|---|---|
| **`worktree`** (v0.1 default) | Full: own dir, index, HEAD | Near-zero — shares the object store; branch visible in the user's repo instantly | Fresh checkout has no `node_modules`/`.venv`, so dependency-heavy gates need an install first |
| `inplace` | None — agent works in the user's checkout | Zero; build cache stays warm | The operator cannot touch the project while it runs; concurrent runs collide; a crash leaves their tree dirty. Needs a project-level lock. |
| `clone` | Full, separate repository | Whole history + tree copied per run | Slow and fat on large repos; branch needs fetching back to review |
| `container` | Full + process/filesystem sandbox | Image build, mount plumbing, credential passing | The honest answer once `bypassPermissions` stops being acceptable — see §12.8 |

The design conclusion: keep `worktree` as the default, expose the choice per project, and
treat `container` as the security-hardening track rather than a performance option.

---

## 16. The v0.2 layer: execution plane above a system of record (added 2026-08-08)

§1–§14 describe a control plane for *runs*. v0.2 added a layer above it for *sprints*, and
the two decisions that shaped it are constraints, not features. Both are load-bearing enough
that a future contributor should meet them before reading any code.

### 16.1 The split

```
EXTERNAL (system of record)              SHELLMATE (execution plane)
──────────────────────────────           ────────────────────────────────────
Sprint · goal · dates          ──read──▶  SprintExecution
Task · priority · criteria     ──read──▶  TaskExecution (FSM, branch, worktree, PR, iterations)
Subtask · order                ──read──▶  (drives execution order only)
                               ◀status──  optional, narrow write-back: state, PR link
```

If the tracker is the truth about *what* to build, ShellMate is the truth about *what
happened when we tried*. It stores execution records keyed by external identity and nothing
else (ADR-0011). Provider state is re-read every tick and always wins — a cached title or
priority is a display convenience, never an input to a decision.

The one concession, named rather than hidden: a `Run` still needs a row in the v0.1 `tasks`
table. Under Scrum orchestration those rows are **work orders**, derived and disposable
(ADR-0014).

### 16.2 Three loops, one pattern

```
SprintOrchestrator   reconciles a sprint against the tracker     (tick: seconds)
  └─ TaskCoordinator advances one Task from its finished Runs    (tick: seconds)
      └─ RunSupervisor reconciles a Run against the agent        (v0.1, unchanged)
```

Every layer recomputes from persisted state rather than reacting to a callback. A callback
fires once and is lost if the daemon dies between the Run finishing and the Task updating;
recomputation cannot lose anything and is idempotent by construction. The cost is a few
seconds of latency, which against a five-hour quota window is not a cost.

The decisions inside each tick are **pure functions** — `sprint_plan.reconcile`,
`sprint_plan.select_ready`, `pr_loop.decide` — so the policy can be read in one file and
tested exhaustively, while the loop above it only does I/O.

### 16.3 The Human Boundary

One object owns it (`services/escalation.py`), every stop carries a reason code, and both
`human.intervention.required` and `.resolved` are events — which is what makes the
intervention rate computable from the log alone. Resolving returns a Task to the *exact*
state it left, carrying the human's note into the next prompt as authoritative.

Two guards are structural rather than behavioural, because a boundary maintained by
remembering is a boundary that eventually leaks:

- Team Mode cannot produce a merge decision under any policy (asserted over the whole
  `MergePolicy` enum);
- `VcsProvider` has no verb for posting a comment. The capability does not exist.

### 16.4 What this layer deliberately does not do

No task creation, splitting or reprioritisation (ADR-0010). No estimation. No ceremonies.
No speaking to another human as the operator. The product thesis is that the human keeps the
planning end and the validation end; everything between is ShellMate's.

See `docs/adr/0003`–`0014` for the individual decisions, and `docs/SPRINTS.md` for the
operator's view.

---

## Appendix: Sources

Landscape research (July 2026): [Claude Code auto-resume feature requests #36320](https://github.com/anthropics/claude-code/issues/36320), [#26775](https://github.com/anthropics/claude-code/issues/26775), [#47276](https://github.com/anthropics/claude-code/issues/47276) · [Claude Code limits explained](https://www.truefoundry.com/blog/claude-code-limits-explained) · [claude-auto-resume](https://shyft.ai/skills/claude-auto-resume), [auto-retry tooling](https://cheapestinference.com/blog/claude-code-usage-limit-auto-retry/) · [Claude Agent SDK overview](https://code.claude.com/docs/en/agent-sdk/overview), [Python SDK reference](https://platform.claude.com/docs/en/agent-sdk/python), [headless/CI usage](https://hidekazu-konishi.com/entry/claude_code_cicd_and_headless_automation.html) · [claude-squad](https://github.com/smtg-ai/claude-squad), [Tmux-Orchestrator](https://github.com/absmartly/Tmux-Orchestrator), [orchestrator roundups](https://amux.io/blog/best-multi-agent-orchestrators-2026/), [agent teams docs](https://code.claude.com/docs/en/agent-teams) · [Happy](https://happy.engineering/), [Omnara](https://remote.omnara.com/), [Claude-Code-Remote](https://github.com/JessyTsui/Claude-Code-Remote) · [OpenHands](https://www.openhands.dev/), [OpenHands SDK paper](https://arxiv.org/html/2511.03690v1) · [Claude Code vs Codex cloud agents](https://www.developersdigest.tech/blog/claude-code-vs-codex-app-2026), [background agent comparisons](https://techsy.io/en/blog/background-coding-agents-compared).



