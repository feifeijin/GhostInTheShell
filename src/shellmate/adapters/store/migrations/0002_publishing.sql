-- v0.2: publishing. Opt-in per project; run records where the work was published.

ALTER TABLE projects ADD COLUMN publish INTEGER NOT NULL DEFAULT 0;
ALTER TABLE projects ADD COLUMN remote TEXT NOT NULL DEFAULT 'origin';
ALTER TABLE projects ADD COLUMN base_branch TEXT;

ALTER TABLE runs ADD COLUMN published_branch TEXT;
ALTER TABLE runs ADD COLUMN pr_url TEXT;
ALTER TABLE runs ADD COLUMN publish_attempts INTEGER NOT NULL DEFAULT 0;
