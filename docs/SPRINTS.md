# Running a sprint

**The model in one sentence:** you plan the sprint in your own tracker, ShellMate executes
it — writing, reviewing, fixing and opening pull requests — and stops whenever the next step
is genuinely yours.

`docs/USAGE.md` covers the v0.1 model: one task, one branch, you drive. This document covers
v0.2: a whole sprint, unattended.

---

## What ShellMate will and will not do

| | |
|---|---|
| **Yours** | what to build · priority · acceptance criteria · splitting work · answering colleagues · pressing Merge |
| **ShellMate's** | writing the code · running your gates · AI review · fixing findings · committing · pushing · opening and updating the PR · reading review comments and implementing the technical ones · drafting replies · the demo and retro paperwork |

ShellMate **never** creates, splits, renames or reprioritises work. There is no table for it
to write to — that is structural, not a policy (ADR-0010, ADR-0011).

---

## 1. Write the sprint

ShellMate reads the sprint from your tracker. With no enterprise tracker, the `file`
provider reads a YAML file **you** write and version-control, in your project repo:

`.shellmate/sprint.yaml`

```yaml
sprint:
  id: "2026-w31"
  name: "Sprint 31"
  goal: "Ship the tools page"
  state: active            # future | active | closed

tasks:
  - id: "T-1"
    title: "Add a Tools link to the toolbar"
    description: "Add the link and the page behind it"
    acceptance_criteria: "Link visible in the toolbar; routes to /tools"
    priority: 10           # lower runs first
    state: ready           # new | ready | in_progress | done | removed
    subtasks:              # optional; order is yours and is respected exactly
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
```

ShellMate **never writes this file.** Edit it while a sprint is running and the change takes
effect on the next tick — reprioritise at 3am and the next task dispatched will honour it.

> Acceptance criteria are the highest-leverage thing you write. They go into the developer's
> prompt *and* the reviewer's, and vague ones are the most common reason a task comes back
> to you as `ambiguous_requirement`.

## 2. Turn orchestration on

`~/.config/shellmate/config.toml`:

```toml
[scrum]
provider = "file"
mode = "solo"                 # or "team"
max_concurrent_tasks = 2      # parallel tasks burn quota in parallel too
```

Register the project as usual, with your verification command:

```bash
shellmate project add ~/code/myapp --gate "npm test" --publish
shellmate daemon run
```

That is the whole setup. The daemon reads the sprint every few seconds and executes it.

## 3. Solo Mode vs Team Mode

| | Solo | Team |
|---|---|---|
| AI review loop | automatic | automatic |
| Technical fix from PR feedback | automatic | automatic |
| Replying to a human reviewer | may post | **drafts only — you send** |
| Ambiguous requirement | escalates | escalates |
| Merge | opt-in auto | **manual, always** |

Team Mode is for a repository you share with colleagues. Its promise is narrow and absolute:
**ShellMate will not speak to another person as you, and will not merge.** A test asserts
that Team Mode cannot produce a merge under any configuration.

Opting into auto-merge, in Solo Mode only:

```bash
shellmate project add ~/code/myapp --merge-policy auto_when_green
```

Even then it refuses on red or pending CI, on conflicts, on unresolved feedback, and in a
repository with no CI at all — "green" with nothing to be green about is not verification.

## 3b. See what it would do — before spending anything

```bash
shellmate sprint plan                 # every project with an active sprint
shellmate sprint plan resumespyweb    # one project
shellmate sprint plan --no-prompts    # just the decision, not the prompt text
shellmate sprint plan --task RS-1     # one task's prompts
```

A dry run. It reads the sprint, works out which task goes next in your priority
order, derives the branch name, and prints the **exact prompts** the developer and
reviewer agents would receive — then stops.

It **writes nothing**: no worktree, no branch, no agent, no tokens. It is safe to run
while the daemon is working, on a live sprint. (A test compares the database byte for
byte before and after, because a dry run that quietly changed something would be
worse than none.)

It also tells you the **cost floor**: at minimum one developer pass and one reviewer
pass per task. Rework rounds, subtasks and PR fixes each add more. It does not guess
at token counts — a made-up number would be trusted precisely because it looks
precise.

Read the prompts before your first real run. They are the part you control.

## 4. Watch it

```bash
shellmate sprint status          # per sprint: done/total, how often it needed you
shellmate needs-me               # the list of things stuck on YOU
shellmate events tail -n 40      # everything, as it happens
```

`shellmate needs-me` is the one to check. If it is empty, ShellMate is working.

## 5. When it stops for you

```
$ shellmate needs-me
tx_9f2a10c3b4  Add a Tools link to the toolbar   a reply to another person (12m ago)
tx_1b77e0aa21  Fix the pagination off-by-one     ready to merge — that button is yours (3m ago)

shellmate needs-me show <id>    to see the full context
```

```bash
shellmate needs-me show tx_9f2a10c3b4
```

shows what happened, the branch, the PR, and — for a comment from a colleague — a **drafted
reply**, clearly marked as not sent. Edit it, send it yourself, then:

```bash
shellmate needs-me resolve tx_9f2a10c3b4 --note "I replied to Bob; the migration is unaffected"
```

The task resumes **exactly where it stopped**, and your note goes into the agent's next
prompt as authoritative guidance. Resolving without a `--note` usually means walking into the
same wall again.

To stop work on something instead:

```bash
shellmate needs-me cancel <id>          # the branch is left alone for you to inspect
```

### Why it stops

| Reason | What it means |
|---|---|
| `ambiguous_requirement` | the acceptance criteria did not answer a question the work raised |
| `needs_human_to_human_communication` | someone asked something, or a colleague was tagged |
| `needs_human_decision` | scope: split this PR, out of scope, different approach |
| `review_iterations_exhausted` | three rounds and the review never converged |
| `pr_iterations_exhausted` | same, on the pull request |
| `merge_authority` | ready; the button is yours |
| `unrecoverable_error` | retrying cannot help (auth, a broken environment) |

## 6. Quota and restarts

Nothing special is required of you. A quota wall pauses *new* task starts and lets in-flight
work wait and resume; the sprint stays alive across the window. Killing the daemon mid-sprint
and starting it again resumes every task on its original branch with its history intact —
both are in the acceptance test.

## 7. The paperwork

When the sprint stops moving, ShellMate writes two files to its data directory (never into
your repo):

```
~/.local/share/shellmate/sprints/sprint-31/DEMO.md
~/.local/share/shellmate/sprints/sprint-31/RETRO.md
```

Or on demand:

```bash
shellmate sprint report
```

**DEMO.md** — what to show, in your priority order, with tracker links and PR links; what is
not done and why, in plain language.

**RETRO.md** — outcome, where it needed you (with reasons), the review-loop histogram, and
suggestions from the data. It says *observations, not conclusions* on purpose: ShellMate
was not in the room.

The number worth watching in the retro is **the share of tasks that ran start to finish
without you**. That is the benchmark for this product — not lines of code.

---

## What is deliberately missing

- **ShellMate does not run your ceremonies.** No standup bot, no automated retro facilitation.
- **It does not talk to your colleagues.** Ever, in Team Mode.
- **It does not estimate.** Story points are a human negotiation.
- **It does not tell you what to build next.** See ADR-0010.
