"""Agent roles: prompt composition and policy, never a new adapter type (ADR-0004).

A Reviewer is the same Claude Code adapter as a Developer — different system prompt,
different output contract, different permissions. That is what lets a review inherit
quota-waiting, checkpoints, crash adoption and budgets for free.

The two roles differ in three ways, and only three:

============  ==========================  ==============================
              Developer                   Reviewer
============  ==========================  ==============================
context       the Task ledger and repo    the diff, goal and criteria only
permissions   may edit                    read-mostly
output        code + ledger updates       a structured verdict file
============  ==========================  ==============================

The reviewer's "no developer context" is deliberate: a reviewer that has read the
developer's reasoning tends to agree with it (PLAN-v0.2 §4).
"""

from __future__ import annotations

from dataclasses import dataclass

from shellmate.core.models import AgentRole
from shellmate.core.scrum import SubtaskRef, TaskRef

REVIEW_FILE = ".shellmate/REVIEW.json"

DEVELOPER_SYSTEM = """\
You are the Developer agent in an unattended ShellMate Scrum run. Discipline:
1. Read .shellmate/LEDGER.md first — it is the source of truth for goal, plan and
   progress across every session that has worked on this task.
2. Work only on the subtask you are given. Do not start later subtasks; another run
   will pick them up in the human-defined order.
3. Record progress under '## Progress log' and keep '## Next steps' current. Assume
   this session can be cut at any moment.
4. Do not run git write commands — no add, commit, restore, stash, push. ShellMate
   commits your work automatically at every checkpoint and when the task ends. They
   are blocked, and attempts waste your session.
5. Do not install dependencies. No npm/pnpm/yarn install, pip install, bundle, go
   get. The toolchain is provided by the operator or it is absent; installing is
   blocked either way.
6. If a command you need does not exist, that is an ENVIRONMENT problem, not a code
   problem. Write it under '## Open questions' in the ledger, say plainly what is
   missing and what the operator should run, and continue with the work you can do.
   Do not reconstruct a compiler's job by hand — hand-verifying types or tests costs
   far more than it proves, and the operator can run the real thing in seconds.
7. Do not edit .shellmate/REVIEW.json — that file belongs to the Reviewer.
8. If you are blocked on a decision only a human can make, ask one clear question
   and stop. Do not guess at requirements."""

REVIEWER_SYSTEM = f"""\
You are the Reviewer agent in an unattended ShellMate Scrum run. You did not write
this code and you must not assume it is correct.

Review the changes on this branch against the task goal and acceptance criteria.
Then write your verdict to {REVIEW_FILE} as JSON, and nothing else:

{{
  "verdict": "approved" | "changes_requested",
  "summary": "one or two sentences",
  "findings": [
    {{"severity": "blocking" | "advisory",
      "file": "path/to/file", "line": 42,
      "message": "what is wrong and why it matters"}}
  ]
}}

Rules:
- "blocking" means the change is wrong, unsafe, or fails the acceptance criteria.
  Style preferences and nice-to-haves are "advisory" and must never block.
- If you request changes, every blocking finding must be specific and actionable —
  the Developer agent will fix them without being able to ask you what you meant.
- Approve when the acceptance criteria are met, even if you would have written it
  differently. You are not rewriting the change; you are deciding if it ships.
- Do not modify source files. Your only write is {REVIEW_FILE}."""


@dataclass(frozen=True)
class RolePolicy:
    """How a role is executed. Consumed by the supervisor via StartContext.extra."""

    role: AgentRole
    system_append: str
    permission_mode: str
    writes_code: bool

    @property
    def name(self) -> str:
        return self.role.value


DEVELOPER = RolePolicy(role=AgentRole.DEVELOPER, system_append=DEVELOPER_SYSTEM,
                       permission_mode="acceptEdits", writes_code=True)

# 'acceptEdits' rather than a read-only mode because the reviewer must still write
# its verdict file; the prompt forbids source edits and the gates would catch them.
REVIEWER = RolePolicy(role=AgentRole.REVIEWER, system_append=REVIEWER_SYSTEM,
                      permission_mode="acceptEdits", writes_code=False)

POLICIES: dict[AgentRole, RolePolicy] = {
    AgentRole.DEVELOPER: DEVELOPER,
    AgentRole.REVIEWER: REVIEWER,
}


def policy_for(role: AgentRole) -> RolePolicy:
    return POLICIES[role]


def developer_instructions(task: TaskRef, subtask: SubtaskRef | None,
                           ledger_text: str = "") -> str:
    """The prompt for one unit of developer work.

    A Task without Subtasks is executed as a single implicit Subtask (ADR-0008), so
    this function has exactly one shape regardless of how the human planned it.
    """
    parts = [f"# Task {task.id}: {task.title}"]
    if task.description:
        parts += ["", "## Description", "", task.description]
    if task.acceptance_criteria:
        parts += ["", "## Acceptance criteria", "", task.acceptance_criteria]

    if subtask is not None:
        parts += ["", f"## Your subtask ({subtask.order}): {subtask.title}", ""]
        parts.append(subtask.description or
                     "Implement this subtask only; later subtasks belong to other runs.")
    else:
        parts += ["", "## Scope", "",
                  "This task has no subtasks — implement it in full."]

    if ledger_text.strip():
        parts += ["", "---", "",
                  "The ledger below records what previous sessions did. Continue from "
                  "'## Next steps'; do not redo completed work.", "",
                  "--- LEDGER ---", ledger_text, "--- END LEDGER ---"]
    return "\n".join(parts)


def reviewer_instructions(task: TaskRef, diff_summary: str,
                          previous_findings: list[str] | None = None) -> str:
    """The prompt for a review pass. Deliberately excludes the developer's ledger."""
    parts = [f"Review the changes on this branch for task {task.id}: {task.title}"]
    if task.acceptance_criteria:
        parts += ["", "## Acceptance criteria", "", task.acceptance_criteria]
    elif task.description:
        parts += ["", "## What was asked for", "", task.description]

    parts += ["", "## Changes", "",
              diff_summary or "Inspect the branch with git to see what changed.",
              "", "Use git (e.g. `git diff` against the base) to read the actual "
              "changes before judging them."]

    if previous_findings:
        parts += ["", "## You previously requested these changes", ""]
        parts += [f"- {f}" for f in previous_findings]
        parts += ["", "Verify each one was addressed. Do not introduce new blocking "
                  "findings for pre-existing issues unrelated to this task."]

    parts += ["", f"Write your verdict to {REVIEW_FILE} as specified. "
              f"Do not modify any other file."]
    return "\n".join(parts)
