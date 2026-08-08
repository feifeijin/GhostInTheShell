-- 0009: an explicit approval gate before an irreversible act (v0.3).
--
-- `answer` was tempting to reuse — WAITING_INPUT already carries free text — but an
-- approval is a decision with exactly three states, and encoding it as prose would
-- make "did the human say yes?" a string comparison. It gets its own column.

ALTER TABLE runs ADD COLUMN approval TEXT NOT NULL DEFAULT '';
ALTER TABLE runs ADD COLUMN approval_note TEXT NOT NULL DEFAULT '';
ALTER TABLE projects ADD COLUMN require_approval INTEGER NOT NULL DEFAULT 0;
