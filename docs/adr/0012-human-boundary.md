# ADR-0012: The Human Boundary — reason codes, and drafts that are never sent

Status: accepted · Date: 2026-08-08

## Context

Knowing when to stop is the product. An agent that answers a colleague on the human's behalf
costs trust that is very hard to win back; an agent that stops too often costs ten seconds.
The asymmetry is enormous and it should be visible in the code.

## Decision

**One object owns the boundary.** `services/escalation.py`. Escalating used to be duplicated
in the orchestrator and the coordinator with slightly different code, which is how a
boundary quietly develops holes.

**Every escalation carries a reason code**, emitted as `human.intervention.required` →
`human.intervention.resolved`. This is what makes the intervention rate computable from the
event log alone.

**Four invariants**, stated once and tested once:

1. An escalated Task holds no concurrency slot. Waiting for a person is not work.
2. Resolving returns to the *exact* state it left — branch, ledger, completed subtasks and
   iteration counters all survive, so answering a question costs one prompt, not one re-run.
3. The human's note reaches the next agent prompt, marked authoritative. Without it "resume"
   means "walk into the same wall again".
4. Nothing is sent on the human's behalf. A draft is stored and shown, labelled *"ShellMate
   will not post this"*.

**Classification is keyword-based, deliberately.** An LLM classifier would be more nuanced
and far less predictable, and predictability is what matters at a trust boundary: a human
can read the rules and know what the system will do.

**Solo Mode moves the boundary narrowly.** The original plan said conversational comments
collapse into technical ones in Solo Mode. Building it showed that is too broad — "why did
you choose this approach?" on your own PR is still a question you wanted answered, not a
licence to silently refactor. What Solo Mode removes is the *third-party* problem, not the
*judgment* problem. Ambiguous comments collapse; questions and scope decisions still
escalate in both modes.

**Bots never trip the boundary.** A linter asking "why is this import unused?" is tool
output wearing a question mark. Treating it as a colleague would make every CI run a
stop-the-world event.

## Consequences

`shellmate needs-me` is named for what it means to the person, not for what it is to the
system. If it is empty, ShellMate is working.

Some escalations will be unnecessary. That is the intended direction of error.
