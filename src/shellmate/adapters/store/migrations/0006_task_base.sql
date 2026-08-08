-- 0006: let a task declare where its branch starts (v0.3 friction pass).
--
-- v0.1 always branched from the project's HEAD. That is right for independent work
-- and wrong for the common follow-up: "now do the second half, on top of the first".
-- Empty means HEAD, so every existing row keeps its behaviour exactly.

ALTER TABLE tasks ADD COLUMN base_ref TEXT NOT NULL DEFAULT '';
