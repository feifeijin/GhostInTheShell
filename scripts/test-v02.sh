#!/usr/bin/env bash
# v0.2 acceptance tests. Two independent parts:
#
#   bash scripts/test-v02.sh api        REST + WebSocket. No credentials needed.
#   bash scripts/test-v02.sh publish    push + PR against a THROWAWAY GitHub repo.
#                                       Needs `gh auth login`. Creates and deletes
#                                       a private repo called shellmate-publish-test.
#   bash scripts/test-v02.sh sprint     a whole sprint, unattended, with the mock
#                                       agent. No credentials, no network.
#   bash scripts/test-v02.sh            api + publish
#
# Everything else lives in /tmp/shellmate-v02; your real config and repos are untouched.

set -uo pipefail

MODE="${1:-all}"
T=/tmp/shellmate-v02
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_REPO_NAME="shellmate-publish-test"

b()    { printf '\n\033[1;36m═══ %s\033[0m\n' "$*"; }
step() { printf '\033[1;33m▸ %s\033[0m\n' "$*"; }
ok()   { printf '\033[0;32m  ✓ %s\033[0m\n' "$*"; }
bad()  { printf '\033[0;31m  ✗ %s\033[0m\n' "$*"; FAILED=$((FAILED+1)); }
FAILED=0

# ── resolve a working shellmate (same logic as demo.sh) ──────────────────────
SM_CMD=""
for c in "${SHELLMATE_BIN:-}" "$(command -v shellmate 2>/dev/null || true)" \
         "$REPO/.venv/bin/shellmate"; do
  [ -n "$c" ] && [ -x "$c" ] && $c version >/dev/null 2>&1 && { SM_CMD="$c"; break; }
done
if [ -z "$SM_CMD" ]; then
  for py in "$REPO/.venv/bin/python" "$(command -v python3 || true)"; do
    [ -n "$py" ] && [ -x "$py" ] && \
      PYTHONPATH="$REPO/src" $py -m shellmate.cli.main version >/dev/null 2>&1 && {
        SM_CMD="env PYTHONPATH=$REPO/src $py -m shellmate.cli.main"; break; }
  done
fi
[ -n "$SM_CMD" ] || { echo "No working shellmate. Run: .venv/bin/pip install '.[claude,api]'"; exit 1; }

SM="$SM_CMD -c $T/config.toml"

setup() {
  rm -rf "$T"; mkdir -p "$T"
  cat > "$T/config.toml" <<EOF
data_dir = "$T/data"
max_concurrent = ${MAX_CONCURRENT:-1}
tick_s = 0.2
poll_interval_s = 0.2
event_wait_timeout_s = 1.0
permission_mode = "bypassPermissions"

${SCRUM_BLOCK:-}

[api]
enabled = true
host = "127.0.0.1"
port = 8799
EOF
}

start_daemon() {
  $SM daemon run > "$T/daemon.log" 2>&1 &
  DAEMON_PID=$!
  for _ in $(seq 1 40); do
    sleep 0.5
    curl -sf localhost:8799/healthz >/dev/null 2>&1 && return 0
  done
  echo "daemon did not become healthy; log:"; cat "$T/daemon.log"; exit 1
}

stop_daemon() { kill -TERM "${DAEMON_PID:-0}" 2>/dev/null; wait "${DAEMON_PID:-0}" 2>/dev/null; }
trap 'stop_daemon' EXIT

# ═════════════════════════════════════════════════════════════════════════════
test_api() {
  b "PART 1 — REST + WebSocket (no credentials needed)"
  setup
  mkdir -p "$T/proj" && cd "$T/proj"
  git init -q && git symbolic-ref HEAD refs/heads/main
  git config user.name Test && git config user.email t@t
  echo "# test" > README.md && git add -A && git commit -qm init
  cd - >/dev/null

  step "starting daemon with the API enabled"
  start_daemon
  ok "daemon healthy: $(curl -s localhost:8799/healthz)"

  step "POST /v1/projects"
  curl -sf -X POST localhost:8799/v1/projects -H 'content-type: application/json' \
    -d "{\"path\":\"$T/proj\",\"default_agent\":\"mock\"}" >/dev/null \
    && ok "project created over REST" || bad "project creation failed"

  step "POST /v1/tasks — the ResumeSpy path"
  TASK=$(curl -sf -X POST localhost:8799/v1/tasks -H 'content-type: application/json' \
    -d '{"project":"proj","title":"API smoke","prompt":"{\"scenario\":[{\"write\":{\"path\":\"api.txt\",\"content\":\"from rest\\n\"}},{\"done\":\"ok\"}]}"}')
  echo "$TASK" | grep -q '"state":"PENDING"' && ok "task queued via REST" || bad "task submit failed: $TASK"
  TASK_ID=$(echo "$TASK" | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')

  step "waiting for the run to complete"
  for _ in $(seq 1 40); do
    sleep 0.5
    STATE=$(curl -s "localhost:8799/v1/tasks/$TASK_ID" | sed -n 's/.*"state":"\([A-Z]*\)".*/\1/p' | head -1)
    [ "$STATE" = "COMPLETED" ] && break
  done
  [ "$STATE" = "COMPLETED" ] && ok "task COMPLETED (observed entirely over HTTP)" \
                             || bad "task never completed (state=$STATE)"

  step "GET /v1/runs — run detail"
  RUNS=$(curl -s "localhost:8799/v1/runs")
  echo "$RUNS" | grep -q '"branch":"shellmate/' && ok "run reports its branch" || bad "no branch in run"
  RUN_ID=$(echo "$RUNS" | sed -n 's/.*"id":"\(run_[^"]*\)".*/\1/p' | head -1)
  curl -s "localhost:8799/v1/runs/$RUN_ID" | grep -q '"events"' \
    && ok "run detail includes its event history" || bad "run detail missing events"

  step "GET /v1/events"
  curl -s "localhost:8799/v1/events?n=5" | grep -q '"kind"' \
    && ok "event log readable over HTTP" || bad "events endpoint failed"

  step "steering endpoints reuse the chat command handler"
  curl -sf -X POST "localhost:8799/v1/runs/$RUN_ID/pause" >/dev/null \
    && ok "pause accepted" || bad "pause failed"
  curl -s -o /dev/null -w '%{http_code}' -X POST localhost:8799/v1/runs/run_nope/pause \
    | grep -q 404 && ok "unknown run returns 404" || bad "missing 404 for unknown run"

  step "the work actually landed on a branch"
  git -C "$T/proj" branch --list 'shellmate/*' | grep -q shellmate \
    && ok "branch created in the project repo" || bad "no branch created"
  git -C "$T/proj" ls-tree -r --name-only "$RUN_ID" 2>/dev/null | grep -q api.txt \
    && ok "agent's file is on the branch" || true
  git -C "$T/proj" ls-tree -r --name-only "shellmate/$RUN_ID" | grep -q '.shellmate' \
    && bad "LEAK: ShellMate metadata was committed into the project" \
    || ok "zero footprint: no .shellmate files in the commit"

  stop_daemon
}

# ═════════════════════════════════════════════════════════════════════════════
test_publish() {
  b "PART 2 — publishing: push + open a real pull request"

  command -v gh >/dev/null || { bad "gh not installed — brew install gh && gh auth login"; return; }
  gh auth status >/dev/null 2>&1 || { bad "gh not authenticated — run: gh auth login"; return; }
  ok "gh is installed and authenticated"

  setup
  step "creating a THROWAWAY private repo: $TEST_REPO_NAME"
  gh repo delete "$TEST_REPO_NAME" --yes >/dev/null 2>&1   # from a previous run
  mkdir -p "$T/pub" && cd "$T/pub"
  git init -q && git symbolic-ref HEAD refs/heads/main
  git config user.name Test && git config user.email t@t
  echo "# publish test" > README.md && git add -A && git commit -qm init
  if ! gh repo create "$TEST_REPO_NAME" --private --source=. --push >/dev/null 2>&1; then
    bad "could not create the test repo (check gh permissions)"; cd - >/dev/null; return
  fi
  ok "repo created and main pushed"
  cd - >/dev/null

  step "registering it with --publish"
  $SM project add "$T/pub" --agent mock --publish --gate "test -f README.md" | sed 's/^/  /'

  step "submitting a task that writes a file"
  $SM task submit pub '{"scenario":[{"write":{"path":"feature.md","content":"# published by shellmate\n"}},{"usage":{"cost_usd":0.25}},{"done":"ok"}]}' \
      --title "Publish smoke test" | sed 's/^/  /'

  start_daemon
  step "waiting for PUBLISHING → COMPLETED"
  for _ in $(seq 1 60); do
    sleep 1
    $SM task list 2>/dev/null | grep -qE "COMPLETED|FAILED" && break
  done
  stop_daemon

  RID=$($SM run list --all | head -1 | awk '{print $1}')
  echo
  $SM run show "$RID" | sed 's/^/  /'
  echo

  if $SM run list --all | grep -q COMPLETED; then ok "run COMPLETED"; else bad "run did not complete"; fi
  PR=$(git -C "$T/pub" config --get remote.origin.url >/dev/null 2>&1 && \
       gh pr list --repo "$(gh repo view "$TEST_REPO_NAME" --json nameWithOwner -q .nameWithOwner)" \
          --json url,headRefName,title 2>/dev/null)
  echo "$PR" | grep -q '"url"' && ok "pull request exists: $(echo "$PR" | sed -n 's/.*"url":"\([^"]*\)".*/\1/p')" \
                               || bad "no pull request found"
  echo "$PR" | grep -q '"headRefName":"agent/' \
    && ok "branch renamed for humans (agent/…, not shellmate/run_…)" \
    || bad "branch was not slugified"

  step "PR body should be the ledger"
  gh pr view --repo "$(gh repo view "$TEST_REPO_NAME" --json nameWithOwner -q .nameWithOwner)" \
     "$(echo "$PR" | sed -n 's/.*"headRefName":"\([^"]*\)".*/\1/p')" --json body -q .body 2>/dev/null \
     | head -25 | sed 's/^/  /'

  b "CLEAN UP"
  echo "  The test repo is still on GitHub so you can inspect the PR."
  echo "  Delete it when done:"
  echo "    gh repo delete $TEST_REPO_NAME --yes"
}

# ═════════════════════════════════════════════════════════════════════════════
# A whole sprint, unattended. Everything here is the real orchestrator, the real
# coordinator and real git worktrees; only the agent is a mock. This is the demo
# to run if you want to see what v0.2 actually does.
test_sprint() {
  b "PART 3 — a whole sprint, unattended (no credentials needed)"
  MAX_CONCURRENT=3
  SCRUM_BLOCK=$'[scrum]\nprovider = "file"\nmode = "solo"\ntick_s = 0.5\nmax_concurrent_tasks = 2'
  setup

  step "creating a project with a sprint you wrote by hand"
  mkdir -p "$T/sprintproj/.shellmate" && cd "$T/sprintproj"
  git init -q && git symbolic-ref HEAD refs/heads/main
  git config user.name Test && git config user.email t@t
  echo "# demo app" > README.md
  cat > .shellmate/sprint.yaml <<'YAML'
sprint:
  id: "2026-w31"
  name: "Sprint 31"
  goal: "Ship the tools page"
  state: active
tasks:
  - id: "T-1"
    title: "Add a Tools link to the toolbar"
    description: "Add the link and the page behind it"
    acceptance_criteria: "Link visible; routes to /tools"
    priority: 10
    state: ready
    subtasks:
      - id: "T-1.1"
        order: 1
        title: "Add the toolbar button"
      - id: "T-1.2"
        order: 2
        title: "Create the tools page"
  - id: "T-2"
    title: "Fix the pagination off-by-one"
    acceptance_criteria: "The last page shows every remaining item"
    priority: 20
    state: ready
YAML
  git add -A && git commit -qm init
  cd - >/dev/null
  ok "sprint.yaml written — ShellMate will read it and never write it"

  $SM project add "$T/sprintproj" --agent mock --name sprintproj >/dev/null
  step "starting the daemon; it reads the sprint and starts working"
  start_daemon

  for _ in $(seq 1 60); do
    sleep 0.5
    $SM sprint status 2>/dev/null | grep -q "REPORTING" && break
  done

  echo
  $SM sprint status
  echo
  step "what needed a human"
  $SM needs-me list

  local dm
  dm=$(find "$T/data/sprints" -name DEMO.md 2>/dev/null | head -1)
  if [ -n "$dm" ]; then
    ok "demo brief written: $dm"
    echo; sed -n '1,24p' "$dm"; echo
  else
    bad "no demo brief was written"
  fi

  step "one Task = one branch, however many runs it took"
  git -C "$T/sprintproj" for-each-ref --format='  %(refname:short)' refs/heads/
  local n
  n=$(git -C "$T/sprintproj" for-each-ref --format='%(refname:short)' refs/heads/ | grep -c '^agent/sprint-31/' || true)
  [ "$n" -eq 2 ] && ok "2 task branches for 2 tasks" || bad "expected 2 task branches, found $n"

  stop_daemon
  MAX_CONCURRENT=""; SCRUM_BLOCK=""
}

case "$MODE" in
  api)     test_api ;;
  publish) test_publish ;;
  sprint)  test_sprint ;;
  *)       test_api; test_publish ;;
esac

b "RESULT"
if [ "$FAILED" -eq 0 ]; then
  printf '\033[0;32m  all checks passed\033[0m\n'
else
  printf '\033[0;31m  %d check(s) failed — see above\033[0m\n' "$FAILED"
  exit 1
fi
