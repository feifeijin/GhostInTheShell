#!/usr/bin/env bash
# Verify everything Claude changed, without trusting anything Claude said.
#
#   bash scripts/verify.sh              checks 1-6 — no credentials, ~2 minutes
#   bash scripts/verify.sh full         + the live GitHub push/PR (needs `gh auth login`)
#
# Nothing here touches your real config, your real database, or any of your repos.
# Everything runs in /tmp/shellmate-verify.

set -uo pipefail

MODE="${1:-quick}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
T=/tmp/shellmate-verify
FAILED=0
PASSED=0

b()    { printf '\n\033[1;36m═══ %s\033[0m\n' "$*"; }
step() { printf '\033[1;33m▸ %s\033[0m\n' "$*"; }
ok()   { printf '\033[0;32m  ✓ %s\033[0m\n' "$*"; PASSED=$((PASSED+1)); }
bad()  { printf '\033[0;31m  ✗ %s\033[0m\n' "$*"; FAILED=$((FAILED+1)); }
note() { printf '    %s\n' "$*"; }

PY="$REPO/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

# ═════════════════════════════════════════════════════════════════════════════
b "1. The package installs"
step "pip install '.[claude,api]'"
if "$PY" -m pip install -q "$REPO"'[claude,api]' --force-reinstall --no-deps 2>"$T.piplog"; then
  ok "installed"
else
  bad "install failed — see $T.piplog"
fi
if "$PY" -c "import shellmate; print(shellmate.__version__)" >/dev/null 2>&1; then
  ok "shellmate imports from the installed package (not just from src/)"
else
  bad "the installed package cannot be imported"
  note "this is the failure that bit you last time; the rest of the checks use src/"
fi

# ═════════════════════════════════════════════════════════════════════════════
b "2. The test suite"
step "pytest — every claim about behaviour is one of these"
if PYTHONPATH="$REPO/src" "$PY" -m pytest "$REPO" -q > "$T.pytest" 2>&1; then
  ok "$(tail -1 "$T.pytest")"
else
  bad "tests failed"; tail -25 "$T.pytest"
fi

step "the same suite again — a suite that only passes sometimes proves nothing"
if PYTHONPATH="$REPO/src" "$PY" -m pytest "$REPO" -q -p no:cacheprovider > "$T.pytest2" 2>&1; then
  ok "$(tail -1 "$T.pytest2")"
else
  bad "second run failed — that is a flake, and it matters"; tail -25 "$T.pytest2"
fi

step "ruff"
if "$PY" -m ruff check "$REPO/src" "$REPO/tests" > "$T.ruff" 2>&1; then
  ok "lint clean"
else
  bad "lint failed"; tail -10 "$T.ruff"
fi

# ═════════════════════════════════════════════════════════════════════════════
b "3. Your existing database survives the upgrade"
step "the six new migrations, applied to a copy of YOUR real database"
REAL_DB="${SHELLMATE_DB:-$HOME/.local/share/shellmate/shellmate.db}"
if [ -f "$REAL_DB" ]; then
  mkdir -p "$T"
  cp "$REAL_DB" "$T/upgrade-test.db"
  BEFORE=$(PYTHONPATH="$REPO/src" "$PY" - "$T/upgrade-test.db" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
v = c.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
p = c.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
t = c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
r = c.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
print(f"{v}|{p}|{t}|{r}")
PY
)
  note "your db is at migration ${BEFORE%%|*} with ${BEFORE#*|} projects/tasks/runs"
  if PYTHONPATH="$REPO/src" "$PY" - "$T/upgrade-test.db" > "$T.migrate" 2>&1 <<'PY'
import asyncio, sys
from shellmate.adapters.store.sqlite import SqliteStore
async def main():
    s = SqliteStore(sys.argv[1])
    await s.connect(); await s.migrate()
    cur = await s.db.execute("SELECT MAX(version) v FROM schema_migrations")
    print("upgraded to", (await cur.fetchone())["v"])
    for p in await s.list_projects():
        print(f"  {p.name}: merge_policy={p.merge_policy.value} "
              f"ci_watch={p.ci_watch} require_approval={p.require_approval}")
        assert p.merge_policy.value == "manual", "upgrade enabled auto-merge!"
        assert not p.ci_watch, "upgrade enabled CI watching!"
        assert not p.require_approval, "upgrade enabled the approval gate!"
    print(f"  {len(await s.list_tasks())} tasks still readable")
    await s.close()
asyncio.run(main())
PY
  then
    ok "upgrades cleanly, and every new capability is still OFF"
    sed 's/^/    /' "$T.migrate"
  else
    bad "YOUR DATABASE DOES NOT UPGRADE — do not start the daemon"
    cat "$T.migrate"
  fi
else
  note "no database at $REAL_DB — nothing to upgrade, skipping"
  ok "skipped (no existing install)"
fi

# ═════════════════════════════════════════════════════════════════════════════
b "4. The CLI surface"
SM=(env PYTHONPATH="$REPO/src" "$PY" -m shellmate.cli.main)
mkdir -p "$T"
cat > "$T/config.toml" <<EOF
data_dir = "$T/data"
EOF
SMC=("${SM[@]}" -c "$T/config.toml")

for cmd in "version" "task --help" "run --help" "needs-me --help" "sprint --help" \
           "approvals" "approve --help" "deny --help"; do
  # shellcheck disable=SC2086
  if "${SMC[@]}" $cmd >/dev/null 2>&1; then
    ok "shellmate $cmd"
  else
    bad "shellmate $cmd"
  fi
done

step "the friction fixes, end to end"
rm -rf "$T/proj" && mkdir -p "$T/proj" && cd "$T/proj"
git init -q && git symbolic-ref HEAD refs/heads/main
git config user.name V && git config user.email v@v
echo x > a.txt && git add -A && git commit -qm init
cd - >/dev/null

"${SMC[@]}" project add "$T/proj" --agent mock --name verifyproj >/dev/null 2>&1
TASK=$("${SMC[@]}" task submit verifyproj "add rate limiting" 2>/dev/null | awk '{print $2}')
if [ -n "$TASK" ]; then
  ok "task submit → $TASK"
  "${SMC[@]}" task show "$TASK" 2>/dev/null | grep -q "add rate limiting" \
    && ok "task show prints the goal you wrote" || bad "task show lost the prompt"
  "${SMC[@]}" task edit "$TASK" --priority 5 2>/dev/null | grep -q "priority" \
    && ok "task edit changes a queued task" || bad "task edit"
  "${SMC[@]}" task cancel "$TASK" 2>/dev/null | grep -q "cancelled" \
    && ok "task cancel removes it" || bad "task cancel"
  "${SMC[@]}" task submit verifyproj x --base nope 2>&1 | grep -q "no branch" \
    && ok "--base refuses a branch that does not exist, at submit time" \
    || bad "--base accepted a nonexistent branch"
else
  bad "task submit produced no id"
fi

# ═════════════════════════════════════════════════════════════════════════════
b "5. A whole sprint, unattended"
step "scripts/test-v02.sh sprint — the real orchestrator, a mock agent"
if bash "$REPO/scripts/test-v02.sh" sprint > "$T.sprint" 2>&1; then
  ok "sprint ran to REPORTING and wrote a demo brief"
  grep -E "Sprint 31|agent/sprint-31" "$T.sprint" | head -4 | sed 's/^/    /'
else
  bad "the sprint demo failed"; tail -25 "$T.sprint"
fi

step "scripts/test-v02.sh api — REST + WebSocket"
if bash "$REPO/scripts/test-v02.sh" api > "$T.api" 2>&1; then
  ok "API and WebSocket work"
else
  bad "the API check failed"; tail -20 "$T.api"
fi

# ═════════════════════════════════════════════════════════════════════════════
b "6. Your ResumeSpyWeb sprint file"
RSW="${RESUMESPY_PATH:-$HOME/Documents/DotCore/ResumeSpy/ResumeSpyWeb}"
if [ -f "$RSW/.shellmate/sprint.yaml" ]; then
  if PYTHONPATH="$REPO/src" "$PY" - "$RSW" > "$T.sprintyaml" 2>&1 <<'PY'
import asyncio, sys
from shellmate.adapters.scrum.file import FileScrumProvider
from shellmate.services.roles import developer_instructions, reviewer_instructions
async def main():
    p = FileScrumProvider()
    s = await p.get_active_sprint(sys.argv[1])
    assert s, "no active sprint"
    print(f"sprint {s.id} '{s.name}' [{s.state.value}]")
    tasks = await p.list_tasks(s)
    assert len(tasks) == 2, f"expected 2 tasks, got {len(tasks)}"
    for t in tasks:
        assert t.is_executable(), f"{t.id} is not executable"
        assert t.acceptance_criteria, f"{t.id} has no acceptance criteria"
        dev = developer_instructions(t, None)
        rev = reviewer_instructions(t, "")
        print(f"  {t.id} prio={t.priority} — {t.title}")
        print(f"     developer prompt {len(dev)} chars, reviewer prompt {len(rev)} chars")
    await p.list_subtasks(tasks[0])
asyncio.run(main())
PY
  then
    ok "parses, both tasks executable, prompts compose"
    sed 's/^/    /' "$T.sprintyaml"
  else
    bad "the sprint file does not parse"; cat "$T.sprintyaml"
  fi
else
  note "no sprint.yaml at $RSW — set RESUMESPY_PATH if it lives elsewhere"
fi

# ═════════════════════════════════════════════════════════════════════════════
if [ "$MODE" = "full" ]; then
  b "7. Live GitHub push and PR"
  step "scripts/test-v02.sh publish — creates and deletes a throwaway private repo"
  if bash "$REPO/scripts/test-v02.sh" publish > "$T.publish" 2>&1; then
    ok "pushed and opened a real PR"
  else
    bad "the live publish path failed"; tail -30 "$T.publish"
  fi
else
  b "7. Live GitHub push and PR — skipped"
  note "run 'bash scripts/verify.sh full' to include it (needs \`gh auth login\`)"
  note "this is the one path that has never run against real GitHub"
fi

# ═════════════════════════════════════════════════════════════════════════════
b "RESULT"
printf '  %d checks passed' "$PASSED"
if [ "$FAILED" -eq 0 ]; then
  printf '\033[0;32m, 0 failed\033[0m\n\n'
  printf '  Nothing here proves ShellMate works with a REAL agent.\n'
  printf '  That is still the next thing, and only you can run it.\n\n'
else
  printf '\033[0;31m, %d FAILED — see above\033[0m\n\n' "$FAILED"
  exit 1
fi
