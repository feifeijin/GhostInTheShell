# ADR-0009: `VcsProvider` was widened before a second provider existed

Status: accepted · Date: 2026-08-08

## Context

Rule of three says do not abstract until you have three cases. We widened `VcsProvider`
with `pr_state`, `pr_reviews` and `merge` while GitHub was still the only implementation.

## Decision

Widen it anyway, and write a provider **contract test suite** at the same time.

The justification is specific rather than general: Azure DevOps is a scheduled deliverable
(Phase K), not a hypothetical. Designing the port against a known second implementation is
different from designing it against an imagined one — and the shape the PR loop needs
(normalized checks, unresolved comments, mergeability) is dictated by the *decision function*
above it, not by GitHub.

## Consequences

The port is defined by behaviour, not by GitHub's JSON. Three invariants are in the contract
suite because the layer above assumes them:

- **No PR is not an error.** An unpublished branch is an ordinary state; a provider that
  raised would turn "too early" into "failed".
- **Reading never mutates.** `pr_state` and `pr_reviews` must not create, edit or merge, so
  the coordinator can poll freely.
- **Merge is explicit.** An unknown merge method is refused, never silently substituted.

The GitHub adapter pays a real cost for this: review threads carry `isResolved` only in
GraphQL, so it queries GraphQL and falls back to REST. The fallback exists because silently
reporting "no feedback" when GraphQL is unavailable would let ShellMate merge over a
reviewer's objection — a wrong answer is worse than a missing capability.

If Azure DevOps turns out not to fit this port, that is a finding worth having early, and
the contract suite is where it will surface.
