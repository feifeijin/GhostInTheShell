-- 0007: remembering what CI told us about a published run (v0.3).
--
-- ci_fix_attempts is the loop bound. Without it, a build that is red for a reason
-- no agent can fix — a broken runner, a missing secret — would queue a fix task
-- every poll, forever, and each one costs a quota window.

ALTER TABLE runs ADD COLUMN ci_fix_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE runs ADD COLUMN ci_last_state TEXT NOT NULL DEFAULT '';
