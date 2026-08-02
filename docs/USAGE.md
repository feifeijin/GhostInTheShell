# Using ShellMate on a real project

**The model in one sentence:** you write a goal, ShellMate hands it to a coding
agent working in a private copy of your repo, and you get a git branch to review.

## What ShellMate requires of your project — the complete list

1. **It is a git repository with at least one commit.** That's it.

There is no second item. Your project can be Go, Rust, Java, C#, Elixir, Swift,
PHP, a Terraform module, a monorepo, or a folder of shell scripts. ShellMate
never inspects your language, build system, dependencies or layout:

- **No config file** is required in your repo, and none is created.
- **No files are added to your commits.** ShellMate's ledger and bookkeeping live
  in `.shellmate/` inside the run's private worktree and are explicitly excluded
  from every commit, so your branch contains only your own files.
- **Verification is whatever command you name.** `--gate "go test ./..."`,
  `--gate "cargo clippy -- -D warnings"`, `--gate "mvn -q verify"`,
  `--gate "make check"` — ShellMate runs the string in a shell and reads the exit
  code. It has no opinion about what a test is.
- **No runtime is installed into your project.** ShellMate is a separate process
  in its own virtualenv; the fact that it happens to be written in Python is
  invisible to your repo.
- **Removal is `git branch -D`.** Delete the branch and every trace is gone.

The one thing that *is* required of the machine, not the project: `git`, and a
working login for whichever coding agent you use.

Set `SM` once so the examples are copy-pasteable:

```bash
alias sm='shellmate'          # add to ~/.zshrc
```

---

## 1. Register a project (once per repo)

```bash
sm project add ~/code/resumespy --gate "pytest -q" --gate "ruff check ."
sm project list
```

Gates are shell commands that must exit 0 before a task is allowed to complete.
If they fail, the agent gets the output back and tries again (twice, then the run
fails). **Gates are your main safety net — set them.** A project with no gates
will happily "complete" broken work.

Nothing is copied into your repo. ShellMate stores a row: name, path, agent, gates.

---

## 2. Set a goal / assign a task

The goal *is* the prompt. It's written into `.shellmate/LEDGER.md` in the run's
worktree and becomes the agent's brief.

```bash
sm task submit resumespy \
  "Add Redis caching to the job-scraper module. Key by (source, query), 6h TTL. \
   Add unit tests. Don't change the public API." \
  --title "Scraper caching"
```

Good prompts for unattended work name the **scope**, the **constraints**, and the
**done condition** — the agent can't ask you a quick question at 3am without
parking the run.

Useful flags:

| Flag | Effect |
|---|---|
| `--title` | short name in notifications and lists |
| `--priority N` | lower runs first (default 100) |
| `--agent claude-code\|mock` | override the project default |

---

## 3. Queue several

Just submit repeatedly. Two run concurrently by default (`max_concurrent` in
config); the rest wait. Runs parked on quota don't hold a slot.

```bash
sm task submit resumespy "Fix the timezone bug in digest emails" --priority 10
sm task submit career-world-engine "Upgrade to Node 22, fix the breakage"
sm task list
```

---

## 4. Watch and intervene

```bash
sm status                          # tasks + in-flight runs at a glance
sm run list                        # in-flight only;  --all includes finished
sm run show <id>                   # full detail + recent events
sm events tail -n 40               # the audit log
sm events tail --run <id>          # one run's history

sm run pause <id>                  # stops at the next safe point
sm run resume <id>                 # also forces an early quota retry
sm run cancel <id>                 # checkpoints, then stops
sm run answer <id> "use Redis, not Memcached"   # when the agent asked something
```

`<id>` accepts a unique suffix — the 6 characters shown in notifications work.

The same verbs work from Telegram once configured (`docs/deploy.md`); they go
through the identical handler, so behaviour can't drift between the two.

---

## 5. Review and merge — this part is plain git

```bash
cd ~/code/resumespy
git log --oneline shellmate/run_a1b2c3     # what it did, checkpoint by checkpoint
git diff main..shellmate/run_a1b2c3        # the actual change
git show shellmate/run_a1b2c3:.shellmate/LEDGER.md   # its plan and reasoning

git merge shellmate/run_a1b2c3             # accept
git branch -D shellmate/run_a1b2c3         # reject — no trace left
```

The branch contains **only your project's own files**. ShellMate's bookkeeping is
excluded from every commit, so merging is safe and you don't need to add anything
to your `.gitignore`. Read the run's reasoning with `sm run ledger <id>` instead.

---

## 6. Known gaps in v0.1, and how to work around them

These are real; none of them block you.

### Can't edit or delete a queued task

There's no `task edit`. To drop a task that hasn't started:

```bash
sqlite3 ~/.local/share/shellmate/shellmate.db \
  "UPDATE tasks SET state='CANCELLED' WHERE id='task_xxxxx';"
```

The scheduler only dispatches `PENDING` rows, so this removes it. To change a
goal, cancel and submit a corrected one.

### Every run starts from `main`, not from a previous run's branch

`--base` doesn't exist yet. For follow-up work, merge first:

```bash
git merge shellmate/run_a1b2c3
sm task submit resumespy "The caching from the last run misses the retry path — fix it"
```

### Can't steer a RUNNING agent

`run answer` only lands when the run is parked in `WAITING_INPUT`. But there's a
neat workaround, because resume always re-reads the ledger:

```bash
sm run pause <id>
$EDITOR ~/.local/share/shellmate/worktrees/<run-id>/.shellmate/LEDGER.md
#   → rewrite '## Next steps' with what you actually want
sm run resume <id>
```

The agent picks up your edited instructions on the next stretch. The ledger is
the steering wheel.

### `run show` doesn't print the original goal

Read it from the ledger instead:

```bash
cat ~/.local/share/shellmate/worktrees/<run-id>/.shellmate/LEDGER.md
```

---

## 7. Sensible first real task

Pick something scoped, verifiable, and low-stakes — the point of the first run is
to see the machine work, not to ship:

```bash
sm project add ~/code/resumespy --gate "pytest -q"
sm task submit resumespy \
  "Add type hints to the utils module and make mypy pass on that file only. \
   Don't touch other modules." \
  --title "Type hints for utils"
sm daemon run          # foreground, so you can watch it
```

Then review the branch. If you like what you see, install the systemd unit and
start queueing real work.
