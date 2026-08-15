"""The task ledger: durable intent, outside any context window.

The rule (ARCHITECTURE.md §5.2): a run must be resumable from repository + ledger
alone, on a fresh session, even on a different agent. The ledger lives inside the
run's worktree (committed with every checkpoint — the branch documents itself)
and is snapshotted into the checkpoint table.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from shellmate.core.models import Project, Run, Task

LEDGER_PATH = ".shellmate/LEDGER.md"
SUPERSEDED_PATH = ".shellmate/LEDGER.superseded.md"

#: Stamped into every ledger ShellMate writes, so a later run can tell whether the
#: file in front of it is its own resume record or somebody else's notes.
#:
#: This is not paranoia. A ledger committed to the default branch is inherited by
#: every worktree cut from it, and the inherited file ends with "Done." An agent
#: reading that as its own history concludes the work is already finished — which
#: is exactly what happened on a real run, and cost a session before anyone noticed
#: the ledger described a different task from three weeks earlier.
#:
#: Keeping the file out of git prevents it too, but that relies on every operator
#: getting .gitignore right in every repository forever. Failing safe here does not.
OWNER_MARK = "<!-- shellmate:owner="

SYSTEM_APPEND = """\
This session runs unattended under ShellMate, a supervisor that survives quota
interruptions. Discipline:
1. Read .shellmate/LEDGER.md first if it exists — it is the source of truth for
   goal, plan, and progress.
2. Before substantial work, write your plan into the '## Plan' section.
3. As you complete steps, record them under '## Progress log' and keep
   '## Next steps' current. Assume the session can be cut at any moment; the
   ledger is how the next session (possibly a different agent) continues.
4. Commit your work with git at sensible points. Never push.
5. If you are blocked on a decision only a human can make, ask one clear
   question and stop."""


def owner_of(run: Run) -> str:
    """What this ledger belongs to.

    The TaskExecution where there is one: a sprint task keeps a single worktree
    and a single ledger across the developer run, the reviewer run, and every
    retry, so keying on the Run would make the reviewer discard the developer's
    record. A v0.1 queue task has one Run and one worktree, so its task id is the
    same thing said differently.
    """
    return run.task_execution_id or run.task_id


def render_initial(task: Task, project: Project, run: Run) -> str:
    return f"""# Task Ledger — {task.title}

{OWNER_MARK}{owner_of(run)} -->

Managed by ShellMate. Keep every section current; this file is the resume
mechanism when sessions are interrupted.

## Goal

{task.prompt}

## Constraints

- Project: {project.name} (branch {run.branch})
- Work only inside this worktree. Commit locally; never push.
- Gates that must pass before completion: {', '.join(project.gates) if project.gates else 'none configured'}

## Plan

(agent: write your plan here before working)

## Next steps

- Read the goal and write a plan.

## Open questions

(none)

## Progress log

- {datetime.now(timezone.utc).isoformat()} run {run.id} created (attempt {run.attempt})
"""


class Ledger:
    def __init__(self, worktree_path: str) -> None:
        self.path = Path(worktree_path) / LEDGER_PATH

    def exists(self) -> bool:
        return self.path.exists()

    def read(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def owner(self) -> str:
        """Whose ledger this is, or "" for one ShellMate did not write.

        An unmarked ledger is treated as foreign rather than as ours. It is either
        a file from before ledgers were stamped or one a human wrote, and in both
        cases claiming it would mean resuming from a history we cannot vouch for.
        """
        for line in self.read().splitlines()[:10]:
            if line.startswith(OWNER_MARK):
                return line[len(OWNER_MARK):].split("-->")[0].strip()
        return ""

    def write_initial(self, task: Task, project: Project, run: Run) -> str:
        """Ensure the worktree holds *this* task's ledger. Returns a note, or "".

        Three cases:

        - no ledger: write one.
        - ours: leave it exactly alone — this is a resume, and the file is the
          entire point of the resume.
        - somebody else's: move it aside and start fresh. Overwriting silently
          would destroy a record; trusting it would resume the wrong task.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.write_text(render_initial(task, project, run), encoding="utf-8")
            return ""

        found = self.owner()
        if found == owner_of(run):
            return ""

        superseded = self.path.parent.parent / SUPERSEDED_PATH
        superseded.parent.mkdir(parents=True, exist_ok=True)
        superseded.write_text(self.read(), encoding="utf-8")
        self.path.write_text(render_initial(task, project, run), encoding="utf-8")
        whose = f"belonged to {found}" if found else "was not written by ShellMate"
        return (f"the worktree already held a ledger that {whose}; it has been moved "
                f"to {SUPERSEDED_PATH} and a fresh one written for this task")

    def append_progress(self, line: str) -> None:
        """Supervisor-authored progress entries (state transitions, checkpoints)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat()
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(f"- {stamp} {line}\n")


def resume_prompt(ledger_text: str, answer: str | None = None,
                  gate_feedback: str | None = None) -> str:
    """Full re-prompt for a fresh session (the durable resume path)."""
    parts = ["You are resuming an interrupted task. The ledger below records the goal, "
             "plan, and progress so far. Continue from '## Next steps'; do not redo "
             "completed work.\n\n--- LEDGER ---\n" + ledger_text + "\n--- END LEDGER ---"]
    if answer:
        parts.append(f"\nHuman answer to your open question: {answer}")
    if gate_feedback:
        parts.append("\nThe completion gates failed. Fix the following and finish:\n"
                     + gate_feedback)
    return "\n".join(parts)


def continue_prompt(answer: str | None = None, gate_feedback: str | None = None) -> str:
    """Short prompt for native session resume (context is already in the session)."""
    if answer:
        return f"Answer: {answer}\nContinue the task. Keep .shellmate/LEDGER.md current."
    if gate_feedback:
        return ("The completion gates failed. Fix the following, update the ledger, "
                "and finish:\n" + gate_feedback)
    return ("Quota is available again. Consult .shellmate/LEDGER.md and continue from "
            "'## Next steps'.")
