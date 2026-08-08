-- 0005: the two things an escalation needs beyond its reason code (Phase G).
--
-- escalation_draft  — a reply ShellMate composed for the human to edit and send.
--                     Stored rather than regenerated so it survives a restart and
--                     so the human sees exactly what was proposed at the time.
-- human_note        — what the human said when resolving. It is fed into the next
--                     agent prompt; without it, "resume" would mean "try the same
--                     thing again and escalate again".

ALTER TABLE task_executions ADD COLUMN escalation_draft TEXT NOT NULL DEFAULT '';
ALTER TABLE task_executions ADD COLUMN human_note TEXT NOT NULL DEFAULT '';
