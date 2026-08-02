#!/usr/bin/env bash
# ShellMate live demo — no Claude account needed, ~60 seconds.
#
#   ./scripts/demo.sh          full demo: quota wall + auto-resume
#   ./scripts/demo.sh crash    same, but kills the daemon mid-wait to show adoption
#
# Everything happens in a throwaway dir (/tmp/shellmate-demo); nothing touches
# your real config or projects.

set -euo pipefail

MODE="${1:-normal}"
DEMO=/tmp/shellmate-demo
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

b()   { printf '\n\033[1;36m═══ %s\033[0m\n' "$*"; }
step(){ printf '\033[1;33m▸ %s\033[0m\n' "$*"; }
run() { printf '\033[0;90m$ %s\033[0m\n' "$*"; eval "$@"; }

# ── resolve a working shellmate command ──────────────────────────────────────
# Tries, in order: $SHELLMATE_BIN, shellmate on PATH, ./.venv's python in module
# mode (works even when an editable install is half-broken). Each candidate is
# *executed*, not just located — a console script can exist while the package
# is unimportable.
works() { $1 version >/dev/null 2>&1; }

SM_CMD=""
for candidate in \
    "${SHELLMATE_BIN:-}" \
    "$(command -v shellmate 2>/dev/null || true)" \
    "$REPO/.venv/bin/shellmate"; do
  [ -n "$candidate" ] && [ -x "$candidate" ] || continue
  if works "$candidate"; then SM_CMD="$candidate"; break; fi
done

if [ -z "$SM_CMD" ]; then
  # Include the interpreter sitting next to a broken console script: a venv whose
  # editable install misfired still has the dependencies and can run module mode.
  sibling_py=""
  [ -n "${SHELLMATE_BIN:-}" ] && sibling_py="$(dirname "$SHELLMATE_BIN")/python"
  for py in "$sibling_py" "$REPO/.venv/bin/python" "$(command -v python3 || true)"; do
    [ -n "$py" ] && [ -x "$py" ] || continue
    if PYTHONPATH="$REPO/src" $py -m shellmate.cli.main version >/dev/null 2>&1; then
      SM_CMD="env PYTHONPATH=$REPO/src $py -m shellmate.cli.main"
      step "Using module mode: $py -m shellmate.cli.main"
      break
    fi
  done
fi

if [ -z "$SM_CMD" ]; then
  cat <<EOF
Could not find a working 'shellmate'. From the repo root:

    python3 -m venv .venv
    .venv/bin/pip install .          # plain install is the most reliable
    bash scripts/demo.sh

If you prefer an editable install and it misbehaves, this also works with no
install of the package itself:

    .venv/bin/pip install pydantic aiosqlite typer httpx 'tomli; python_version<"3.11"'
    bash scripts/demo.sh             # the script falls back to module mode
EOF
  exit 1
fi

SM="$SM_CMD -c $DEMO/config.toml"

# ── setup ────────────────────────────────────────────────────────────────────
b "SETUP — a throwaway project and an isolated ShellMate"
rm -rf "$DEMO"; mkdir -p "$DEMO"
cat > "$DEMO/config.toml" <<EOF
data_dir = "$DEMO/data"
tick_s = 0.2
poll_interval_s = 0.2
event_wait_timeout_s = 1.0
resume_jitter_s = [0.0, 0.5]
EOF

step "Create a git project for the agent to work in"
mkdir -p "$DEMO/demo-project"
# `git init -b` needs git >= 2.28; symbolic-ref works on every version.
git -C "$DEMO/demo-project" init -q
git -C "$DEMO/demo-project" symbolic-ref HEAD refs/heads/main
git -C "$DEMO/demo-project" config user.name "Demo"
git -C "$DEMO/demo-project" config user.email "demo@example.com"
echo "# Demo project" > "$DEMO/demo-project/README.md"
git -C "$DEMO/demo-project" add -A
git -C "$DEMO/demo-project" commit -qm "initial commit"

step "Register it with ShellMate (agent=mock so no quota is spent)"
run "$SM project add $DEMO/demo-project --agent mock --gate \"test -f README.md\""

# ── the task ─────────────────────────────────────────────────────────────────
b "THE TASK — an agent that will hit a quota wall mid-work"
step "The mock agent replays this script; a real agent emits the same events"
cat <<'EOF'
  1. output  "Analyzing the codebase..."
  2. usage   $0.35 spent
  3. LIMIT   quota exhausted, resets shortly   ← the wall
  4. output  "Quota back. Continuing from the ledger."
  5. usage   $0.10 spent
  6. done    "Feature complete."
EOF

SCENARIO='{"scenario": [
  {"output": "Analyzing the codebase..."},
  {"write": {"path": "ratelimit.go", "content": "package ratelimit\n\n// written before the quota wall\nfunc Allow() bool { return true }\n"}},
  {"usage": {"tokens_in": 4200, "tokens_out": 1800, "cost_usd": 0.35}},
  {"progress": "plan written to ledger"},
  {"limit": {"reset_in": '"${WALL_SECONDS:-8}"', "window": "5h"}},
  {"output": "Quota back. Continuing from the ledger."},
  {"write": {"path": "ratelimit_test.go", "content": "package ratelimit\n\n// written after the automatic resume\n"}},
  {"usage": {"tokens_in": 900, "tokens_out": 600, "cost_usd": 0.10}},
  {"done": "Feature complete."}
]}'

run "$SM task submit demo-project '$SCENARIO' --title \"Add rate limiting\""

# ── run it ───────────────────────────────────────────────────────────────────
# Note: never pipe the daemon into another command here — $! must be the daemon's
# own PID so we can signal it. Log to a file and tail that for live output.
start_daemon() {
  $SM daemon run >> "$DEMO/daemon.log" 2>&1 &
  DAEMON_PID=$!
}
stop_tail() { [ -n "${TAIL_PID:-}" ] && kill "$TAIL_PID" 2>/dev/null || true; }
trap 'stop_tail; kill -TERM "${DAEMON_PID:-0}" 2>/dev/null || true' EXIT

b "RUN — daemon starts; watch the state machine work"
: > "$DEMO/daemon.log"
start_daemon
tail -f "$DEMO/daemon.log" | sed 's/^/  /' &
TAIL_PID=$!
sleep 2

if [ "$MODE" = "crash" ]; then
  b "CRASH TEST — killing the daemon while the run waits for quota"
  until $SM run list 2>/dev/null | grep -q WAITING_QUOTA; do sleep 0.3; done
  step "Run is parked in WAITING_QUOTA. Sending SIGKILL -9 (worst case: no cleanup)"
  run "$SM run list"
  kill -9 "$DAEMON_PID" 2>/dev/null || true
  wait "$DAEMON_PID" 2>/dev/null || true
  sleep 1
  step "Daemon is dead — but the run survives in SQLite:"
  run "$SM run list"
  step "Restarting the daemon (systemd does this for you in production)"
  start_daemon
fi

# wait for completion
for _ in $(seq 1 90); do
  sleep 1
  if $SM task list 2>/dev/null | grep -qE "COMPLETED|FAILED"; then break; fi
done
sleep 1
kill -TERM "$DAEMON_PID" 2>/dev/null || true
wait "$DAEMON_PID" 2>/dev/null || true
stop_tail
sleep 0.3

# ── the evidence ─────────────────────────────────────────────────────────────
b "RESULT"
run "$SM task list"
run "$SM run list --all"

RUN_ID=$($SM run list --all | head -1 | awk '{print $1}')

b "EVIDENCE 1 — the state machine trail (the audit log)"
$SM events tail -n 100 --run "$RUN_ID" \
  | grep -E "run.state_changed|checkpoint.saved|quota.observed|gate.result" \
  | sed "s/^/  /"

b "EVIDENCE 2 — work committed on a reviewable branch"
run "git -C $DEMO/demo-project log --oneline shellmate/$RUN_ID"
step "files on the branch — only the project's own, no ShellMate bookkeeping"
git -C "$DEMO/demo-project" ls-tree -r --name-only "shellmate/$RUN_ID" | sed 's/^/  /'

b "EVIDENCE 3 — the ledger: how a fresh session knows where to continue"
step "kept outside your repo; read it with: sm run ledger $RUN_ID"
$SM run ledger "$RUN_ID" | tail -10 | sed 's/^/  /'

b "DONE — no human touched it after 'task submit'"
echo "  Explore further:"
echo "    $SM run show $RUN_ID"
echo "    $SM events tail -n 40"
echo "    git -C $DEMO/demo-project checkout shellmate/$RUN_ID"
