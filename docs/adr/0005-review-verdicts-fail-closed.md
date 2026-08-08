# ADR-0005: Review verdicts fail closed — anything unreadable is not an approval

Status: accepted · Date: 2026-08-08

## Context

The reviewer writes `.shellmate/REVIEW.json`. An LLM will sometimes write prose around it,
wrap it in a code fence, invent a verdict word, omit findings, or crash before writing
anything at all.

Whatever the parser does with those cases *is* the safety property of the review loop.

## Decision

**Anything ShellMate cannot read as an explicit approval is not an approval.**

Concretely:

| Input | Verdict |
|---|---|
| missing file, empty, malformed JSON, unknown verdict word | `ERROR` → rework |
| `changes_requested` with no findings | `ERROR` (the developer would be told to fix nothing) |
| `approved` **with** blocking findings | rework — the specific claim beats the vague one |
| finding with an unrecognised severity | blocking |
| advisory findings only | approved; nits must never stall the loop |

A stale verdict file is deleted before every review pass, so a reviewer that crashes cannot
inherit the previous pass's approval.

## Consequences

The asymmetry is intentional and it costs something: mislabelling a nit as blocking wastes
one iteration and some quota. Mislabelling a real defect as advisory ships a bug. We pay the
first to avoid the second.

The failure mode this creates is a loop that reworks forever on a broken reviewer. That is
why the iteration bound exists (ADR-0012's `review_iterations_exhausted`): after three
rounds it stops and asks a human, rather than burning a quota window on a parser problem.
