-- 0012: the approval gate, on the path that actually publishes (v0.3).
--
-- `require_approval` was honoured by the Supervisor, which publishes standalone
-- v0.1 runs, and ignored by the Orchestrator, which publishes sprint Tasks. A
-- project registered with --require-approval therefore pushed without asking,
-- because the sprint path never consulted the flag.
--
-- Pushing is the first irreversible act in the pipeline: everything before it lives
-- in a private worktree on a local branch and is undone with `git branch -D`. It is
-- the one step that was gated, and the gate was on the wrong door.
--
--   publish_approved   a human said yes, once, for this Task. Persisted because the
--                      decision has to survive a restart — re-asking after every
--                      daemon bounce is how an approval prompt becomes noise, and a
--                      prompt people dismiss reflexively protects nothing.
--
--   publish_attempts   bounded retries. A rejected push was retried every six
--                      seconds forever; a non-fast-forward rejection never becomes
--                      a fast-forward by waiting, so the loop was infinite by
--                      construction.
--
-- Existing rows default to not-approved, which is the safe direction: a task
-- mid-flight through an upgrade asks before it pushes rather than assuming it may.

ALTER TABLE task_executions ADD COLUMN publish_approved INTEGER NOT NULL DEFAULT 0;
ALTER TABLE task_executions ADD COLUMN publish_attempts INTEGER NOT NULL DEFAULT 0;
