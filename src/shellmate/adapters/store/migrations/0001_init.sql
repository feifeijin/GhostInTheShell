-- ShellMate schema v1. Append-only events; state tables authoritative.

CREATE TABLE IF NOT EXISTS projects (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    path          TEXT NOT NULL,
    default_agent TEXT NOT NULL DEFAULT 'claude-code',
    gates         TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id         TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    title      TEXT NOT NULL,
    prompt     TEXT NOT NULL,
    agent      TEXT,
    priority   INTEGER NOT NULL DEFAULT 100,
    state      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_dispatch ON tasks(state, priority, created_at);

CREATE TABLE IF NOT EXISTS runs (
    id                TEXT PRIMARY KEY,
    task_id           TEXT NOT NULL REFERENCES tasks(id),
    project_id        TEXT NOT NULL,
    agent             TEXT NOT NULL,
    state             TEXT NOT NULL,
    desired_state     TEXT NOT NULL DEFAULT 'ACTIVE',
    attempt           INTEGER NOT NULL DEFAULT 1,
    session_id        TEXT,
    session_resumable INTEGER NOT NULL DEFAULT 0,
    worktree_path     TEXT,
    branch            TEXT,
    resume_at         TEXT,
    pending_question  TEXT,
    answer            TEXT,
    usage             TEXT NOT NULL DEFAULT '{}',
    budget            TEXT NOT NULL DEFAULT '{}',
    gate_retries      INTEGER NOT NULL DEFAULT 0,
    error             TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_state ON runs(state);
CREATE INDEX IF NOT EXISTS idx_runs_task ON runs(task_id);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    kind       TEXT NOT NULL,
    project_id TEXT,
    task_id    TEXT,
    run_id     TEXT,
    data       TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, id);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, id);

CREATE TABLE IF NOT EXISTS checkpoints (
    id         TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL REFERENCES runs(id),
    ts         TEXT NOT NULL,
    git_ref    TEXT,
    session_id TEXT,
    ledger     TEXT NOT NULL DEFAULT '',
    reason     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ckpt_run ON checkpoints(run_id, ts);

CREATE TABLE IF NOT EXISTS quota_windows (
    id          TEXT PRIMARY KEY,
    provider    TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    reset_at    TEXT,
    window_kind TEXT NOT NULL DEFAULT 'unknown',
    note        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_quota_provider ON quota_windows(provider, observed_at);
