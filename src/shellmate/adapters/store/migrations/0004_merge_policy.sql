-- 0004: per-project merge authority (Phase E).
--
-- Defaults are deliberately the conservative ones, so an existing database that
-- upgrades into this migration gains no new permission to act on its own.

ALTER TABLE projects ADD COLUMN merge_policy TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE projects ADD COLUMN merge_method TEXT NOT NULL DEFAULT 'squash';
