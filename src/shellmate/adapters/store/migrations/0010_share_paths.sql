-- 0010: paths shared from the main checkout into every worktree (v0.3).
--
-- A git worktree shares .git but NOT gitignored files, so a JS project's 520MB of
-- node_modules is simply absent and no gate can run. Symlinking is the cheap fix:
-- no copy, no disk cost, and the paths are gitignored so they cannot be committed.
--
-- Empty by default. Sharing writable state between worktrees is a real trade —
-- two agents running `npm install` concurrently would fight — so it is opt-in.

ALTER TABLE projects ADD COLUMN share_paths TEXT NOT NULL DEFAULT '[]';
