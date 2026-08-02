# Demonstrating ShellMate

Two scripted demos, no Claude account required, nothing touched outside
`/tmp/shellmate-demo`. Both are verified working.

```bash
cd GhostInTheShell
python3 -m venv .venv && .venv/bin/pip install -e .   # or: uv tool install .
export SHELLMATE_BIN=$PWD/.venv/bin/shellmate         # skip if shellmate is on PATH

./scripts/demo.sh          # ~25s — quota wall + automatic resume
./scripts/demo.sh crash    # ~35s — same, but SIGKILLs the daemon mid-wait
```

`WALL_SECONDS=5 ./scripts/demo.sh` shortens the simulated quota window.

---

## What the audience should watch

### Demo 1 — the core promise

The agent is scripted to spend $0.35, hit a quota limit that resets shortly, then
finish after resuming. Nobody touches anything after `task submit`.

```
run.state_changed   QUEUED     → PREPARING       worktree + branch created
run.state_changed   PREPARING  → RUNNING         agent session live
quota.observed      provider=mock window=5h      reset time learned
checkpoint.saved    reason=quota git_ref=4f54520 work committed, ledger saved
run.state_changed   RUNNING    → WAITING_QUOTA   ← the wall; slot released
run.state_changed   WAITING_QUOTA → RESUMING     ← window reopened, +jitter
run.state_changed   RESUMING   → RUNNING         session continues
run.state_changed   RUNNING    → FINALIZING      agent says done
gate.result         passed=True                  verification ran
checkpoint.saved    reason=final
run.state_changed   FINALIZING → COMPLETED
```

Then the receipts:

```
$ git log --oneline shellmate/run_6d98b84968
d74bb1c shellmate: checkpoint (final)
4f54520 shellmate: checkpoint (quota)     ← work saved *before* the wait
bf5f1bc initial commit
```

**The line that lands:** "Between those two commits the agent was dead for hours.
Nobody was awake. The work was on disk the whole time."

### Demo 2 — crash recovery

Same run, but the daemon is `kill -9`'d while parked in `WAITING_QUOTA` — no
cleanup, no graceful shutdown, worst case:

```
run list  →  run_fe9e2e9ad6 WAITING_QUOTA   (daemon alive)
kill -9
run list  →  run_fe9e2e9ad6 WAITING_QUOTA   (daemon dead — state is in SQLite)

… restart …
run.state_changed  WAITING_QUOTA → ADOPTING       ← new daemon finds the orphan
run.state_changed  ADOPTING      → WAITING_QUOTA  ← resumes waiting where it left off
run.state_changed  WAITING_QUOTA → RESUMING
run.state_changed  FINALIZING    → COMPLETED
```

**The line that lands:** "The daemon is disposable. The run is not."

---

## Three questions you'll get

**"How does it know the quota came back?"**
The Claude Agent SDK emits a structured `RateLimitEvent` carrying `status` and
`resets_at`; the adapter turns that into a canonical `limit.reached` event with a
real reset timestamp. A regex pack over error text is the fallback when structure
is missing. Resume is scheduled at reset + 30–180s of jitter (so every ShellMate
user on Earth doesn't stampede the API at the top of the hour), and adapters that
support a cheap probe confirm capacity before burning the attempt.

**"How does the agent remember what it was doing?"**
Three layers, in preference order: the git worktree (the work itself), the agent's
native session id (`--resume`, an optimization), and `.shellmate/LEDGER.md` — a
committed file holding goal, plan, progress, and next steps. The rule the design
enforces: *a run must be resumable from repo + ledger alone*, on a fresh session,
even under a different agent vendor. Context windows are cache; git is state.

**"What stops it running wild for eight hours?"**
Budget caps (cost/tokens) kill a run mid-stream without retry; gates (your test and
lint commands) must pass before `COMPLETED`, with a bounded feedback loop back to
the agent when they fail; every run is isolated in its own worktree and branch, so
the blast radius is one branch you can delete.

---

## Demoing with a real agent

Same script, one flag different — drop `--agent mock` and let it use `claude-code`
on a scratch repo with a small real task. Requires `claude login` on that machine
and the `[claude]` extra installed. Expect a real run to take minutes rather than
seconds; for a live audience, the mock demo tells the story better because the
quota wall arrives on cue.

---

## Live-poking commands

```bash
SM="shellmate -c /tmp/shellmate-demo/config.toml"
$SM status                     # everything at a glance
$SM run show <run-id>          # full detail + recent events for one run
$SM events tail -n 40          # the audit log
$SM run pause <run-id>         # takes effect at the next safe point
$SM run cancel <run-id>        # checkpoints, then stops
git -C /tmp/shellmate-demo/demo-project show shellmate/<run-id>:.shellmate/LEDGER.md
```

Every one of those verbs is the *same handler* the Telegram bot calls — so
"pause from my phone" is not a separate code path, it's the same command with a
different transport.
