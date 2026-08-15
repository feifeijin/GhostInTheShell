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

## 4b. Let it open the PR for you (v0.2)

Opt in per project, and a run that passes its gates pushes a branch and opens a
pull request — then stops. ShellMate never merges; you do that on GitHub.

```bash
sm project add ~/code/resumespy --gate "npm ci && npm run build" --publish
#   --remote upstream     push somewhere other than origin
#   --base develop        PR against a branch other than the repo default
```

Requirements: the GitHub CLI (`gh auth login`) and a working `git push`.
**ShellMate stores no token** — it uses your existing git and `gh` logins, so a
compromised daemon leaks no new credential.

What you get: a branch named for the task (`agent/toolbar-tools-link-b4f796`, not
`shellmate/run_...`), and a PR whose body is the run's ledger — goal, plan,
progress, gate results, token usage — plus a reminder that an unsupervised agent
wrote it.

```bash
sm run show <id>          # includes the PR url once published
```

Safety behaviour worth knowing: publishing is skipped when gates fail; transient
network failures retry with backoff; auth or permission failures fail immediately
and tell you the work is still safe on the local branch. Re-publishing updates the
existing PR instead of opening a second one.

## 4c. Drive it from your own code (v0.2 REST API)

Turn it on in config (`[api] enabled = true`), then:

```bash
curl localhost:8787/healthz
curl -X POST localhost:8787/v1/tasks -H 'content-type: application/json' \
     -d '{"project":"resumespy","title":"Add caching","prompt":"..."}'
curl "localhost:8787/v1/runs?active=true"
curl -X POST localhost:8787/v1/runs/<id>/answer -H 'content-type: application/json' \
     -d '{"text":"use redis"}'
```

Live event stream: `ws://localhost:8787/v1/events/stream`.

It binds to loopback and refuses to start on a public address without
`api.token` set (or `SHELLMATE_API_TOKEN`). Reach it remotely over SSH or
Tailscale rather than exposing the port. This is also the integration point for
IM tools — point a webhook at `/v1/tasks` instead of writing a bot per platform.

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

## 6. Managing work after you have queued it

These were all gaps in v0.1. They are the friction pass, and they exist because of
things that went wrong in real use.

### See what you actually asked for

```bash
shellmate task show <id>          # the goal, the base, the runs, in one place
shellmate task show 4ab21f        # any unique id suffix works
```

`run show` deliberately omits the prompt — it can be pages long. `task show` is
where "what did I ask for?" gets answered.

### Change or drop a queued task

```bash
shellmate task edit <id> --prompt "do it this way instead" --priority 5
shellmate task cancel <id>
```

Editing a **running** task is refused. The agent already has the old prompt in its
context and the ledger already records the old goal; changing the row underneath it
would produce a run whose history disagrees with its instructions. Cancel and
resubmit, or steer the live run with `shellmate run answer`.

Cancelling a running task sets the run's desired state rather than killing it — the
supervisor checkpoints on its way out, and the branch is left in place.

### Build on a previous run's branch

```bash
shellmate task submit myproj "now add the tests" --base shellmate/run_abc123
```

Without `--base`, every run starts from the project's HEAD, which is right for
independent work and wrong for "now do the second half". A branch that does not exist
is refused at submit time, while you are still at the keyboard.

### Clean up finished runs

```bash
shellmate run archive <id>              # remove the worktree and the branch
shellmate run archive all               # sweep every finished run
shellmate run archive <id> --keep-branch
```

Archiving **refuses** if the branch is unmerged and was never pushed — that would
delete the only copy of the work — and the refusal tells you how to look at it first:

```
shellmate/run_abc is not merged into main and was never pushed —
archiving would delete the only copy of that work.
Look at it first:  git log main..shellmate/run_abc
Then either merge it, or archive with --force if it is worth nothing.
```

### About the cost number

ShellMate shows tokens first and dollars as a parenthetical estimate:

```
12.4k tokens (~$1.60)
```

On a Claude Pro or Max subscription **nothing is billed** — that figure is what the
same tokens would cost at list API prices, and your real constraint is the quota
window, not the money. `run show` spells this out. If you are on API billing, the
number is the one you want.

## 5b. Give the agent a working environment

```bash
shellmate project add ~/code/myapp \
  --share node_modules \
  --gate "npm run type-check" --gate "npm run lint"
```

**This is not optional for most projects.** A git worktree shares `.git` but *not*
gitignored files, so `node_modules`, `.venv` and `vendor` are simply absent — and
every gate dies with `command not found`. `--share` symlinks them in: no copy, no
disk cost, and they stay gitignored so they can never be committed.

Without it, ShellMate's first real sprint produced a correct fix it could not
compile, then spent a quota window hand-verifying types against `tsconfig.json`
because it had no compiler and had been told its code was broken.

Use `--share .venv` for Python, `--share vendor` for Go or PHP, and repeat the flag
for as many paths as you need.

## 5c. Stopping

```bash
shellmate stop            # graceful: it checkpoints, then exits
shellmate stop --now      # immediate: kills the agents too
```

`shellmate stop` does **not** need the daemon's cooperation. `run cancel` writes an
intent that a supervisor honours *between* agent stretches — no use when the agent
mid-stretch is the thing spending your quota. `stop` signals the process directly.

`--now` loses work since the last checkpoint. The branch and every earlier
checkpoint survive, always.

## 5d. Set a ceiling

```toml
# ~/.config/shellmate/config.toml
[budget]
max_tokens = 400_000        # per task
# max_cost_usd = 5.00       # per task, at list API prices
# run_max_tokens = 150_000  # one agent session; keep below the task ceiling
# sprint_max_tokens = 2_000_000
```

```bash
shellmate task submit myapp "fix the flaky test" --max-tokens 50_000
shellmate status            # shows the ceiling, set or not
```

Unset means unlimited, and unlimited is not a neutral default — the thing being
metered runs while you sleep and has no other reason to stop. Before this existed,
ShellMate's ceiling was whatever your provider's quota happened to be.

**A task ceiling is not a session ceiling.** One task is a developer session, a
reviewer session, a gate retry and however many resumes a quota wall forces. The
task ceiling covers all of them together; that is the number you mean when you ask
what a task cost. `run_max_tokens` bounds any single session underneath it, and a
session never starts with more headroom than the task has left.

Hitting the ceiling stops that task and tells you why. It is not retried — a budget
is your decision, not a transient failure. The branch and every checkpoint survive,
so raising the ceiling and resuming picks up where it stopped.

A sprint ceiling behaves differently on purpose: reaching it pauses *dispatch* while
letting work already in flight finish. Killing something you have already paid for
to save money is the wrong trade.

### Don't commit `.shellmate/LEDGER.md`

ShellMate never commits its own bookkeeping — `.shellmate/` is excluded from every
commit it makes. But if that file ever reaches your default branch by another
route, **every worktree cut from that branch inherits it**, and the inherited
ledger ends with "Done."

```bash
git rm --cached .shellmate/LEDGER.md .shellmate/base_sha
printf '.shellmate/LEDGER.md\n.shellmate/base_sha\n' >> .gitignore
```

Keep `.shellmate/sprint.yaml` tracked — that one is yours and belongs in git.

ShellMate now stamps each ledger with the task it belongs to and moves a foreign
one to `.shellmate/LEDGER.superseded.md` rather than trusting it, so this is
belt-and-braces. It is still worth doing: the archived file is a symptom, and you
would rather not see it every run.

## 5e. Starting over

```bash
shellmate reset             # shows what it would remove
shellmate reset --yes       # does it
```

Removes the worktrees, the branches ShellMate created, and the database — so the
next test starts from nothing. The deletion list comes from the database rather than
from a name pattern, which is the whole safety argument: a branch called
`agent/sprint-32/rs-1` that ShellMate has no record of creating is somebody's work
and is left alone.

Never touched: your repository, its own branches, and `.shellmate/sprint.yaml` —
that file is your sprint definition, not an execution of it. Branches that were
pushed are kept and listed with the command to remove them, because someone may be
reviewing one.

Refuses to run while the daemon is up: `shellmate stop` first.

## 6. Ask me before you push

```bash
shellmate project add ~/code/myapp --publish --require-approval
```

The work still happens unattended. Only the push waits:

```
🔐 Add rate limiting
ready to push to origin — your call
branch shellmate/run_abc123 · 12.4k tokens (~$1.60)
all 2 gates passed

approve: shellmate approve run_abc123
deny:    shellmate deny run_abc123 --note "..."
```

```bash
shellmate approvals               # what is waiting on you
shellmate approve <id>
shellmate deny <id> --note "wrong approach"
```

**The gate is on pushing and nothing else** — not on starting a run, not on each
file written, not on committing. Those are all reversible: they happen in a private
worktree on a branch nobody else can see, and `git branch -D` undoes every one. A
push is the first act with a consequence on someone else's machine. Gating anything
earlier produces the failure that kills approval systems: so many prompts that you
stop reading them.

**Denying is not a failure.** The run completes, the branch stays, and you have
exactly what you would have had anyway minus a push you did not want. A run parked
for approval holds no work slot, so the rest of the queue keeps moving.

## 6a. Let it fix its own red build

```bash
shellmate project add ~/code/myapp --publish --ci-watch --gate "npm test"
```

With `--ci-watch`, ShellMate polls the PR it opened. If CI goes red it queues a
**normal task** on the same branch with the failure as the goal — no special
pipeline, so quota waiting, gates and re-publishing to the same PR all work exactly
as they already do.

It stops in three ways, because an unattended loop that spends a quota window per
attempt needs to:

- **two attempts**, then it asks you instead;
- **the same failing checks twice** means the last fix did not work, and trying
  again with the same information will not help;
- it is **off by default** — this queues work without being asked.

The fixing agent is pointed at the CI configuration and told to run the same
commands locally, not to guess from check names. If the failure is outside the
repository — a missing secret, an unavailable service — it is told to say so in the
ledger and stop rather than work around it.

## 6b. Queue work from your phone

Chat could always *steer* runs — pause, resume, cancel, answer. From v0.3 it can
also *create* them, but only for someone you have said may do that.

```
task myapp fix the 500 on /save
task myapp /bug it 500s when the title is empty
```

### Why this needs a role

Steering work you already approved is not the same as creating it. A prompt is an
instruction to an agent with write access to your repository, so `task` requires the
**author** role, which no chat channel has by default:

```toml
[identity]
default_role = "operator"           # observer | operator | author

[identity.roles]
"telegram:123456789" = "author"     # this person may queue work
```

`operator` is the default because that is what a channel allowlist already meant
before roles existed — upgrading ShellMate does not take away anything that worked.
The CLI and console are always `author`: someone with a shell on the box can do
anything already, and pretending otherwise would be security theatre.

A denied command tells the person exactly what to add and where, and is recorded in
the event log.

### Templates, so the phone command stays short

```toml
[templates.bug]
title = "Bug"
prompt = "Reproduce and fix this bug, then add a regression test.\n\n{subject}"
priority = 10
```

Then `task myapp /bug it 500s when the title is empty` queues the full prompt with
the rest of the line substituted for `{subject}`. Typing a careful prompt on a phone
is how you get a careless prompt.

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
