# ADR-0007: `merge_policy` defaults to manual; auto-merge is Solo Mode only

Status: accepted · Date: 2026-08-08

## Context

Merging is the one irreversible act in the pipeline. Everything else ShellMate does lives on
a branch a human can delete without consequence.

## Decision

`MergePolicy.MANUAL` is the default and stays the default. `AUTO_WHEN_GREEN` is opt-in per
project, and even then a merge requires **all** of:

- Solo Mode — refused outright in Team Mode, for any policy;
- no unresolved human feedback and no `changes_requested` block;
- CI green, with no pending checks;
- the branch mergeable (no conflicts);
- **something that actually verified the change** — at least one CI check, or local gates
  that ran. "Green" in a repository with no CI at all is silence, not verification, and
  auto-merging there would mean no machine anywhere checked the work.

The whole policy is a single pure function, `pr_loop.decide()`, so it can be read end to end
and tested exhaustively rather than inferred from scattered conditions.

## Consequences

In Team Mode, ShellMate stops at `AWAITING_MERGE` forever. That is correct: a repository
shared with colleagues has social rules no CI signal encodes — who reviews what, when a
release is frozen, whose morning gets ruined by a bad merge.

`AWAITING_MERGE` is recorded as a human intervention (with reason `merge_authority`) but
does **not** become `NEEDS_HUMAN`. The human merging in their browser is enough; requiring
`shellmate needs-me resolve` on top would be busywork. Recording it matters because
otherwise every sprint report would claim ShellMate needed nobody while every task sat
waiting for someone to press a button.

The guard is structural: `VcsProvider` has no verb for posting a comment, and a test asserts
Team Mode cannot produce a `MERGE` action under any policy. The boundary is enforced by the
absence of the capability, not by remembering not to use it.
