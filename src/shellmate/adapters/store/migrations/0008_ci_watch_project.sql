-- 0008: CI watching is per project, and off by default (v0.3).
--
-- It queues work unattended, so it is opt-in twice over: this flag, and a project
-- that publishes at all.

ALTER TABLE projects ADD COLUMN ci_watch INTEGER NOT NULL DEFAULT 0;
