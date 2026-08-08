-- v0.2 Scrum execution. NOTE what is absent: there are no `sprints`, `tasks` or
-- `subtasks` tables. Those belong to the external tracker (ADR-0011). Everything
-- here records what ShellMate *did*, keyed by the tracker's identifiers.

CREATE TABLE IF NOT EXISTS sprint_executions (
    id                   TEXT PRIMARY KEY,
    project_id           TEXT NOT NULL REFERENCES projects(id),
    provider             TEXT NOT NULL,
    external_sprint_id   TEXT NOT NULL,
    sprint_name          TEXT NOT NULL DEFAULT '',
    sprint_goal          TEXT NOT NULL DEFAULT '',
    state                TEXT NOT NULL,
    mode                 TEXT NOT NULL DEFAULT 'solo',
    max_concurrent_tasks INTEGER NOT NULL DEFAULT 2,
    budget               TEXT NOT NULL DEFAULT '{}',
    usage                TEXT NOT NULL DEFAULT '{}',
    started_at           TEXT,
    closed_at            TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

-- One execution session per external sprint per project: re-running `sprint start`
-- must resume, never fork a second session over the same sprint.
CREATE UNIQUE INDEX IF NOT EXISTS idx_sx_external
    ON sprint_executions(project_id, provider, external_sprint_id);

CREATE TABLE IF NOT EXISTS task_executions (
    id                       TEXT PRIMARY KEY,
    sprint_execution_id      TEXT NOT NULL REFERENCES sprint_executions(id),
    project_id               TEXT NOT NULL,
    provider                 TEXT NOT NULL,
    external_task_id         TEXT NOT NULL,
    external_url             TEXT NOT NULL DEFAULT '',
    title                    TEXT NOT NULL DEFAULT '',
    priority                 INTEGER NOT NULL DEFAULT 100,
    state                    TEXT NOT NULL,
    branch                   TEXT,
    worktree_path            TEXT,
    published_branch         TEXT,
    pr_url                   TEXT,
    current_subtask_order    INTEGER,
    completed_subtask_ids    TEXT NOT NULL DEFAULT '[]',
    review_iterations        INTEGER NOT NULL DEFAULT 0,
    pr_review_iterations     INTEGER NOT NULL DEFAULT 0,
    escalation_reason        TEXT,
    escalation_detail        TEXT NOT NULL DEFAULT '',
    escalated_at             TEXT,
    resumed_at               TEXT,
    state_before_escalation  TEXT,
    usage                    TEXT NOT NULL DEFAULT '{}',
    error                    TEXT,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL
);

-- Exactly one execution per external task per sprint session. This is what makes
-- the orchestrator's reconcile step idempotent tick after tick.
CREATE UNIQUE INDEX IF NOT EXISTS idx_tx_external
    ON task_executions(sprint_execution_id, external_task_id);
CREATE INDEX IF NOT EXISTS idx_tx_state ON task_executions(state);

CREATE TABLE IF NOT EXISTS review_cycles (
    id                TEXT PRIMARY KEY,
    task_execution_id TEXT NOT NULL REFERENCES task_executions(id),
    iteration         INTEGER NOT NULL,
    kind              TEXT NOT NULL DEFAULT 'local',
    reviewer_run_id   TEXT,
    verdict           TEXT NOT NULL DEFAULT 'error',
    summary           TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rev_task ON review_cycles(task_execution_id, iteration);

CREATE TABLE IF NOT EXISTS findings (
    id              TEXT PRIMARY KEY,
    review_cycle_id TEXT NOT NULL REFERENCES review_cycles(id),
    severity        TEXT NOT NULL DEFAULT 'blocking',
    source          TEXT NOT NULL DEFAULT 'ai_review',
    file            TEXT NOT NULL DEFAULT '',
    line            INTEGER,
    message         TEXT NOT NULL DEFAULT '',
    resolved        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_find_cycle ON findings(review_cycle_id);

-- Runs gain their place in the Scrum hierarchy. Still no new Run states.
ALTER TABLE runs ADD COLUMN role TEXT NOT NULL DEFAULT 'developer';
ALTER TABLE runs ADD COLUMN task_execution_id TEXT;
ALTER TABLE runs ADD COLUMN external_subtask_id TEXT;
ALTER TABLE runs ADD COLUMN review_cycle_id TEXT;
CREATE INDEX IF NOT EXISTS idx_runs_taskexec ON runs(task_execution_id);
