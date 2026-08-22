"""SQLite implementation of the StateStore port.

Single-writer discipline: the daemon holds one long-lived connection; the CLI opens
short-lived connections for quick reads/updates. WAL mode + busy_timeout make that safe.
Run rows are owned exclusively by their supervisor while active, so read-modify-write
races on the same row do not occur by construction.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import aiosqlite

from shellmate.core.events import PlatformEvent
from shellmate.core.models import (
    Budget,
    Checkpoint,
    EscalationReason,
    Finding,
    Project,
    QuotaObservation,
    ReviewCycle,
    Run,
    RunState,
    SprintBudget,
    SprintExecution,
    SprintExecutionState,
    Task,
    TaskExecution,
    TaskExecutionState,
    TaskState,
    Usage,
)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _dt(value: datetime) -> str:
    return value.isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class SqliteStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._db: aiosqlite.Connection | None = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("store not connected")
        return self._db

    async def connect(self) -> None:
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA foreign_keys=ON")
        await self._db.execute("PRAGMA busy_timeout=5000")
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    # -- migrations --------------------------------------------------------
    async def migrate(self) -> None:
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations("
            "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
        await self.db.commit()
        cur = await self.db.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations")
        row = await cur.fetchone()
        current = row["v"]
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = int(path.name.split("_", 1)[0])
            if version <= current:
                continue
            await self.db.executescript(path.read_text())
            await self.db.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (version, _dt(datetime.now().astimezone())))
            await self.db.commit()

    # -- projects ----------------------------------------------------------
    async def upsert_project(self, project: Project) -> None:
        await self.db.execute(
            "INSERT INTO projects(id, name, path, default_agent, gates, publish, remote,"
            " base_branch, merge_policy, merge_method, ci_watch, require_approval,"
            " share_paths, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(name) DO UPDATE SET path=excluded.path,"
            " default_agent=excluded.default_agent, gates=excluded.gates,"
            " publish=excluded.publish, remote=excluded.remote,"
            " base_branch=excluded.base_branch, merge_policy=excluded.merge_policy,"
            " merge_method=excluded.merge_method, ci_watch=excluded.ci_watch,"
            " require_approval=excluded.require_approval,"
            " share_paths=excluded.share_paths",
            (project.id, project.name, project.path, project.default_agent,
             json.dumps(project.gates), int(project.publish), project.remote,
             project.base_branch, project.merge_policy.value, project.merge_method,
             int(project.ci_watch), int(project.require_approval),
             json.dumps(project.share_paths), _dt(project.created_at)))
        await self.db.commit()

    async def get_project(self, ref: str) -> Project | None:
        cur = await self.db.execute(
            "SELECT * FROM projects WHERE id = ? OR name = ?", (ref, ref))
        row = await cur.fetchone()
        return self._project(row) if row else None

    async def list_projects(self) -> list[Project]:
        cur = await self.db.execute("SELECT * FROM projects ORDER BY name")
        return [self._project(r) for r in await cur.fetchall()]

    @staticmethod
    def _project(row: Any) -> Project:
        return Project(id=row["id"], name=row["name"], path=row["path"],
                       default_agent=row["default_agent"], gates=json.loads(row["gates"]),
                       publish=bool(row["publish"]), remote=row["remote"],
                       base_branch=row["base_branch"],
                       merge_policy=row["merge_policy"], merge_method=row["merge_method"],
                       ci_watch=bool(row["ci_watch"]),
                       require_approval=bool(row["require_approval"]),
                       share_paths=json.loads(row["share_paths"] or "[]"),
                       created_at=_parse_dt(row["created_at"]))

    # -- tasks -------------------------------------------------------------
    async def add_task(self, task: Task) -> None:
        await self.db.execute(
            "INSERT INTO tasks(id, project_id, title, prompt, agent, priority, state,"
            " base_ref, max_tokens, max_cost_usd, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task.id, task.project_id, task.title, task.prompt, task.agent, task.priority,
             task.state.value, task.base_ref, task.max_tokens, task.max_cost_usd,
             _dt(task.created_at), _dt(task.updated_at)))
        await self.db.commit()

    async def get_task(self, task_id: str) -> Task | None:
        cur = await self.db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
        row = await cur.fetchone()
        return self._task(row) if row else None

    async def list_tasks(self, states: list[TaskState] | None = None) -> list[Task]:
        if states:
            marks = ",".join("?" * len(states))
            cur = await self.db.execute(
                f"SELECT * FROM tasks WHERE state IN ({marks})"
                " ORDER BY priority, created_at", [s.value for s in states])
        else:
            cur = await self.db.execute("SELECT * FROM tasks ORDER BY priority, created_at")
        return [self._task(r) for r in await cur.fetchall()]

    async def update_task(self, task: Task) -> None:
        task.updated_at = datetime.now().astimezone()
        await self.db.execute(
            "UPDATE tasks SET title=?, prompt=?, agent=?, priority=?, state=?,"
            " base_ref=?, max_tokens=?, max_cost_usd=?, updated_at=? WHERE id=?",
            (task.title, task.prompt, task.agent, task.priority, task.state.value,
             task.base_ref, task.max_tokens, task.max_cost_usd,
             _dt(task.updated_at), task.id))
        await self.db.commit()

    async def next_pending_task(self) -> Task | None:
        cur = await self.db.execute(
            "SELECT * FROM tasks WHERE state = ? ORDER BY priority, created_at LIMIT 1",
            (TaskState.PENDING.value,))
        row = await cur.fetchone()
        return self._task(row) if row else None

    @staticmethod
    def _task(row: Any) -> Task:
        return Task(id=row["id"], project_id=row["project_id"], title=row["title"],
                    prompt=row["prompt"], agent=row["agent"], priority=row["priority"],
                    state=TaskState(row["state"]), base_ref=row["base_ref"],
                    max_tokens=row["max_tokens"], max_cost_usd=row["max_cost_usd"],
                    created_at=_parse_dt(row["created_at"]),
                    updated_at=_parse_dt(row["updated_at"]))

    # -- runs --------------------------------------------------------------
    async def add_run(self, run: Run) -> None:
        await self.db.execute(
            "INSERT INTO runs(id, task_id, project_id, agent, state, desired_state, attempt,"
            " session_id, session_resumable, worktree_path, branch, resume_at,"
            " pending_question, answer, usage, budget, gate_retries, error,"
            " published_branch, pr_url, publish_attempts, ci_fix_attempts,"
            " ci_last_state, approval, approval_note, role, task_execution_id,"
            " external_subtask_id, review_cycle_id, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            " ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            self._run_row(run))
        await self.db.commit()

    async def update_run(self, run: Run) -> None:
        run.updated_at = datetime.now().astimezone()
        row = self._run_row(run)
        await self.db.execute(
            "UPDATE runs SET task_id=?, project_id=?, agent=?, state=?, desired_state=?,"
            " attempt=?, session_id=?, session_resumable=?, worktree_path=?, branch=?,"
            " resume_at=?, pending_question=?, answer=?, usage=?, budget=?, gate_retries=?,"
            " error=?, published_branch=?, pr_url=?, publish_attempts=?,"
            " ci_fix_attempts=?, ci_last_state=?, approval=?, approval_note=?, role=?,"
            " task_execution_id=?, external_subtask_id=?, review_cycle_id=?,"
            " created_at=?, updated_at=? WHERE id=?",
            row[1:] + (run.id,))
        await self.db.commit()

    async def get_run(self, run_id: str) -> Run | None:
        cur = await self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,))
        row = await cur.fetchone()
        return self._run(row) if row else None

    async def list_runs(self, states: list[RunState] | None = None,
                        task_id: str | None = None,
                        task_execution_id: str | None = None) -> list[Run]:
        query, params = "SELECT * FROM runs", []
        clauses = []
        if states:
            clauses.append(f"state IN ({','.join('?' * len(states))})")
            params.extend(s.value for s in states)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if task_execution_id:
            clauses.append("task_execution_id = ?")
            params.append(task_execution_id)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at"
        cur = await self.db.execute(query, params)
        return [self._run(r) for r in await cur.fetchall()]

    @staticmethod
    def _run_row(run: Run) -> tuple:
        return (run.id, run.task_id, run.project_id, run.agent, run.state.value,
                run.desired_state.value, run.attempt, run.session_id,
                int(run.session_resumable), run.worktree_path, run.branch,
                _dt(run.resume_at) if run.resume_at else None, run.pending_question,
                run.answer, run.usage.model_dump_json(), run.budget.model_dump_json(),
                run.gate_retries, run.error, run.published_branch, run.pr_url,
                run.publish_attempts, run.ci_fix_attempts, run.ci_last_state,
                run.approval, run.approval_note,
                run.role.value, run.task_execution_id,
                run.external_subtask_id, run.review_cycle_id,
                _dt(run.created_at), _dt(run.updated_at))

    @staticmethod
    def _run(row: Any) -> Run:
        return Run(id=row["id"], task_id=row["task_id"], project_id=row["project_id"],
                   agent=row["agent"], state=RunState(row["state"]),
                   desired_state=row["desired_state"], attempt=row["attempt"],
                   session_id=row["session_id"],
                   session_resumable=bool(row["session_resumable"]),
                   worktree_path=row["worktree_path"], branch=row["branch"],
                   resume_at=_parse_dt(row["resume_at"]),
                   pending_question=row["pending_question"], answer=row["answer"],
                   usage=Usage.model_validate_json(row["usage"]),
                   budget=Budget.model_validate_json(row["budget"]),
                   gate_retries=row["gate_retries"], error=row["error"],
                   published_branch=row["published_branch"], pr_url=row["pr_url"],
                   publish_attempts=row["publish_attempts"],
                   ci_fix_attempts=row["ci_fix_attempts"],
                   ci_last_state=row["ci_last_state"], approval=row["approval"],
                   approval_note=row["approval_note"], role=row["role"],
                   task_execution_id=row["task_execution_id"],
                   external_subtask_id=row["external_subtask_id"],
                   review_cycle_id=row["review_cycle_id"],
                   created_at=_parse_dt(row["created_at"]),
                   updated_at=_parse_dt(row["updated_at"]))

    # -- events ------------------------------------------------------------
    async def append_event(self, event: PlatformEvent) -> int:
        cur = await self.db.execute(
            "INSERT INTO events(ts, kind, project_id, task_id, run_id, data)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (_dt(event.ts), event.kind, event.project_id, event.task_id, event.run_id,
             json.dumps(event.data, default=str)))
        await self.db.commit()
        event.id = cur.lastrowid
        return event.id

    async def tail_events(self, n: int = 50, run_id: str | None = None,
                          project_id: str | None = None) -> list[PlatformEvent]:
        clauses, params = [], []
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        cur = await self.db.execute(
            f"SELECT * FROM events{where} ORDER BY id DESC LIMIT ?", [*params, n])
        rows = list(await cur.fetchall())
        rows.reverse()
        return [PlatformEvent(id=r["id"], ts=_parse_dt(r["ts"]), kind=r["kind"],
                              project_id=r["project_id"], task_id=r["task_id"],
                              run_id=r["run_id"], data=json.loads(r["data"]))
                for r in rows]

    # -- checkpoints -------------------------------------------------------
    async def add_checkpoint(self, checkpoint: Checkpoint) -> None:
        await self.db.execute(
            "INSERT INTO checkpoints(id, run_id, ts, git_ref, session_id, ledger, reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (checkpoint.id, checkpoint.run_id, _dt(checkpoint.ts), checkpoint.git_ref,
             checkpoint.session_id, checkpoint.ledger, checkpoint.reason))
        await self.db.commit()

    async def latest_checkpoint(self, run_id: str) -> Checkpoint | None:
        cur = await self.db.execute(
            "SELECT * FROM checkpoints WHERE run_id = ? ORDER BY ts DESC, id DESC LIMIT 1",
            (run_id,))
        row = await cur.fetchone()
        if not row:
            return None
        return Checkpoint(id=row["id"], run_id=row["run_id"], ts=_parse_dt(row["ts"]),
                          git_ref=row["git_ref"], session_id=row["session_id"],
                          ledger=row["ledger"], reason=row["reason"])

    # -- v0.2 scrum execution ----------------------------------------------
    async def upsert_sprint_execution(self, sx: SprintExecution) -> None:
        """Idempotent on (project, provider, external sprint) — starting a sprint
        twice resumes the same session rather than forking a second one."""
        sx.updated_at = datetime.now().astimezone()
        await self.db.execute(
            "INSERT INTO sprint_executions(id, project_id, provider, external_sprint_id,"
            " sprint_name, sprint_goal, state, mode, max_concurrent_tasks, budget, usage,"
            " started_at, closed_at, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(project_id, provider, external_sprint_id) DO UPDATE SET"
            " sprint_name=excluded.sprint_name, sprint_goal=excluded.sprint_goal,"
            " state=excluded.state, mode=excluded.mode,"
            " max_concurrent_tasks=excluded.max_concurrent_tasks,"
            # `usage` is absent here for the same reason it is absent from the
            # task_execution upsert: add_usage() owns it, and it increments in SQL.
            " budget=excluded.budget,"
            " started_at=excluded.started_at, closed_at=excluded.closed_at,"
            " updated_at=excluded.updated_at",
            (sx.id, sx.project_id, sx.provider, sx.external_sprint_id, sx.sprint_name,
             sx.sprint_goal, sx.state.value, sx.mode.value, sx.max_concurrent_tasks,
             sx.budget.model_dump_json(), sx.usage.model_dump_json(),
             _dt(sx.started_at) if sx.started_at else None,
             _dt(sx.closed_at) if sx.closed_at else None,
             _dt(sx.created_at), _dt(sx.updated_at)))
        await self.db.commit()

    async def get_sprint_execution(self, sx_id: str) -> SprintExecution | None:
        cur = await self.db.execute("SELECT * FROM sprint_executions WHERE id = ?", (sx_id,))
        row = await cur.fetchone()
        return self._sprint_execution(row) if row else None

    async def find_sprint_execution(self, project_id: str, provider: str,
                                    external_sprint_id: str) -> SprintExecution | None:
        cur = await self.db.execute(
            "SELECT * FROM sprint_executions WHERE project_id=? AND provider=?"
            " AND external_sprint_id=?", (project_id, provider, external_sprint_id))
        row = await cur.fetchone()
        return self._sprint_execution(row) if row else None

    async def list_sprint_executions(
            self, states: list[SprintExecutionState] | None = None,
            project_id: str | None = None) -> list[SprintExecution]:
        query, params = "SELECT * FROM sprint_executions", []
        clauses = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if states:
            clauses.append(f"state IN ({','.join('?' * len(states))})")
            params.extend(s.value for s in states)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        cur = await self.db.execute(query + " ORDER BY created_at", params)
        return [self._sprint_execution(r) for r in await cur.fetchall()]

    @staticmethod
    def _sprint_execution(row: Any) -> SprintExecution:
        return SprintExecution(
            id=row["id"], project_id=row["project_id"], provider=row["provider"],
            external_sprint_id=row["external_sprint_id"], sprint_name=row["sprint_name"],
            sprint_goal=row["sprint_goal"], state=SprintExecutionState(row["state"]),
            mode=row["mode"], max_concurrent_tasks=row["max_concurrent_tasks"],
            budget=SprintBudget.model_validate_json(row["budget"]),
            usage=Usage.model_validate_json(row["usage"]),
            started_at=_parse_dt(row["started_at"]), closed_at=_parse_dt(row["closed_at"]),
            created_at=_parse_dt(row["created_at"]), updated_at=_parse_dt(row["updated_at"]))

    async def upsert_task_execution(self, tx: TaskExecution) -> None:
        """Idempotent on (sprint execution, external task) — the orchestrator calls
        this every tick for every task it sees."""
        tx.updated_at = datetime.now().astimezone()
        await self.db.execute(
            "INSERT INTO task_executions(id, sprint_execution_id, project_id, provider,"
            " external_task_id, external_url, title, priority, state, branch,"
            " worktree_path, published_branch, pr_url, current_subtask_order,"
            " completed_subtask_ids, review_iterations, pr_review_iterations,"
            " escalation_reason, escalation_detail, escalation_draft, human_note,"
            " escalated_at, resumed_at,"
            " state_before_escalation, usage, budget, publish_approved, publish_attempts,"
            " error, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            " ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(sprint_execution_id, external_task_id) DO UPDATE SET"
            " external_url=excluded.external_url, title=excluded.title,"
            " priority=excluded.priority, state=excluded.state, branch=excluded.branch,"
            " worktree_path=excluded.worktree_path,"
            " published_branch=excluded.published_branch, pr_url=excluded.pr_url,"
            " current_subtask_order=excluded.current_subtask_order,"
            " completed_subtask_ids=excluded.completed_subtask_ids,"
            " review_iterations=excluded.review_iterations,"
            " pr_review_iterations=excluded.pr_review_iterations,"
            " escalation_reason=excluded.escalation_reason,"
            " escalation_detail=excluded.escalation_detail,"
            " escalation_draft=excluded.escalation_draft,"
            " human_note=excluded.human_note,"
            " escalated_at=excluded.escalated_at, resumed_at=excluded.resumed_at,"
            " state_before_escalation=excluded.state_before_escalation,"
            # `usage` is deliberately absent: it is only ever changed by add_usage(),
            # which increments in SQL. Writing it here from an in-memory copy would
            # let a caller holding a tx read seconds ago silently erase the tokens a
            # concurrent Run spent in between — and the whole point of a ceiling is
            # that the number it guards is not quietly wrong.
            " budget=excluded.budget,"
            " publish_approved=excluded.publish_approved,"
            " publish_attempts=excluded.publish_attempts,"
            " error=excluded.error, updated_at=excluded.updated_at",
            (tx.id, tx.sprint_execution_id, tx.project_id, tx.provider,
             tx.external_task_id, tx.external_url, tx.title, tx.priority, tx.state.value,
             tx.branch, tx.worktree_path, tx.published_branch, tx.pr_url,
             tx.current_subtask_order, json.dumps(tx.completed_subtask_ids),
             tx.review_iterations, tx.pr_review_iterations,
             tx.escalation_reason.value if tx.escalation_reason else None,
             tx.escalation_detail, tx.escalation_draft, tx.human_note,
             _dt(tx.escalated_at) if tx.escalated_at else None,
             _dt(tx.resumed_at) if tx.resumed_at else None,
             tx.state_before_escalation.value if tx.state_before_escalation else None,
             tx.usage.model_dump_json(), tx.budget.model_dump_json(),
             int(tx.publish_approved), tx.publish_attempts, tx.error,
             _dt(tx.created_at), _dt(tx.updated_at)))
        await self.db.commit()

    async def add_usage(self, *, task_execution_id: str | None = None,
                        sprint_execution_id: str | None = None,
                        tokens_in: int = 0, tokens_out: int = 0,
                        cost_usd: float = 0.0) -> Usage | None:
        """Add one session's spend to a task's running total, and its sprint's.

        Incremented in SQL rather than read-modify-written in Python, because two
        Runs of the same sprint spend concurrently — a developer on one task and a
        reviewer on another — and the last writer of a Python-side sum would erase
        the other's tokens. A ceiling computed from a number that drifts downward
        under load is not a ceiling.

        Returns the task's new total, so the caller can check it against the
        ceiling without a second read.
        """
        if not tokens_in and not tokens_out and not cost_usd:
            return None
        bump = (" usage = json_set(usage,"
                " '$.tokens_in',  COALESCE(json_extract(usage, '$.tokens_in'),  0) + ?,"
                " '$.tokens_out', COALESCE(json_extract(usage, '$.tokens_out'), 0) + ?,"
                " '$.cost_usd',   COALESCE(json_extract(usage, '$.cost_usd'),   0) + ?)")
        args = (tokens_in, tokens_out, cost_usd)
        if sprint_execution_id:
            await self.db.execute(
                f"UPDATE sprint_executions SET{bump} WHERE id = ?",
                (*args, sprint_execution_id))
        total: Usage | None = None
        if task_execution_id:
            await self.db.execute(
                f"UPDATE task_executions SET{bump} WHERE id = ?",
                (*args, task_execution_id))
            cur = await self.db.execute(
                "SELECT usage FROM task_executions WHERE id = ?", (task_execution_id,))
            row = await cur.fetchone()
            if row:
                total = Usage.model_validate_json(row["usage"])
        await self.db.commit()
        return total

    async def get_task_execution(self, tx_id: str) -> TaskExecution | None:
        cur = await self.db.execute("SELECT * FROM task_executions WHERE id = ?", (tx_id,))
        row = await cur.fetchone()
        return self._task_execution(row) if row else None

    async def find_task_execution(self, sprint_execution_id: str,
                                  external_task_id: str) -> TaskExecution | None:
        cur = await self.db.execute(
            "SELECT * FROM task_executions WHERE sprint_execution_id=?"
            " AND external_task_id=?", (sprint_execution_id, external_task_id))
        row = await cur.fetchone()
        return self._task_execution(row) if row else None

    async def list_task_executions(self, sprint_execution_id: str | None = None,
                                   states: list[TaskExecutionState] | None = None
                                   ) -> list[TaskExecution]:
        query, params = "SELECT * FROM task_executions", []
        clauses = []
        if sprint_execution_id:
            clauses.append("sprint_execution_id = ?")
            params.append(sprint_execution_id)
        if states:
            clauses.append(f"state IN ({','.join('?' * len(states))})")
            params.extend(s.value for s in states)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY priority, created_at"
        cur = await self.db.execute(query, params)
        return [self._task_execution(r) for r in await cur.fetchall()]

    @staticmethod
    def _task_execution(row: Any) -> TaskExecution:
        reason = row["escalation_reason"]
        before = row["state_before_escalation"]
        return TaskExecution(
            id=row["id"], sprint_execution_id=row["sprint_execution_id"],
            project_id=row["project_id"], provider=row["provider"],
            external_task_id=row["external_task_id"], external_url=row["external_url"],
            title=row["title"], priority=row["priority"],
            state=TaskExecutionState(row["state"]), branch=row["branch"],
            worktree_path=row["worktree_path"], published_branch=row["published_branch"],
            pr_url=row["pr_url"], current_subtask_order=row["current_subtask_order"],
            completed_subtask_ids=json.loads(row["completed_subtask_ids"]),
            review_iterations=row["review_iterations"],
            pr_review_iterations=row["pr_review_iterations"],
            escalation_reason=EscalationReason(reason) if reason else None,
            escalation_detail=row["escalation_detail"],
            escalation_draft=row["escalation_draft"], human_note=row["human_note"],
            escalated_at=_parse_dt(row["escalated_at"]),
            resumed_at=_parse_dt(row["resumed_at"]),
            state_before_escalation=TaskExecutionState(before) if before else None,
            usage=Usage.model_validate_json(row["usage"]),
            budget=Budget.model_validate_json(row["budget"] or "{}"),
            publish_approved=bool(row["publish_approved"]),
            publish_attempts=row["publish_attempts"],
            error=row["error"],
            created_at=_parse_dt(row["created_at"]),
            updated_at=_parse_dt(row["updated_at"]))

    async def add_review_cycle(self, cycle: ReviewCycle) -> None:
        await self.db.execute(
            "INSERT INTO review_cycles(id, task_execution_id, iteration, kind,"
            " reviewer_run_id, verdict, summary, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (cycle.id, cycle.task_execution_id, cycle.iteration, cycle.kind.value,
             cycle.reviewer_run_id, cycle.verdict.value, cycle.summary,
             _dt(cycle.created_at)))
        await self.db.commit()

    async def list_review_cycles(self, task_execution_id: str) -> list[ReviewCycle]:
        cur = await self.db.execute(
            "SELECT * FROM review_cycles WHERE task_execution_id = ?"
            " ORDER BY iteration, created_at", (task_execution_id,))
        return [ReviewCycle(id=r["id"], task_execution_id=r["task_execution_id"],
                            iteration=r["iteration"], kind=r["kind"],
                            reviewer_run_id=r["reviewer_run_id"], verdict=r["verdict"],
                            summary=r["summary"], created_at=_parse_dt(r["created_at"]))
                for r in await cur.fetchall()]

    async def add_findings(self, findings: list[Finding]) -> None:
        if not findings:
            return
        await self.db.executemany(
            "INSERT INTO findings(id, review_cycle_id, severity, source, file, line,"
            " message, resolved, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(f.id, f.review_cycle_id, f.severity.value, f.source.value, f.file, f.line,
              f.message, int(f.resolved), _dt(f.created_at)) for f in findings])
        await self.db.commit()

    async def list_findings(self, review_cycle_id: str | None = None,
                            task_execution_id: str | None = None) -> list[Finding]:
        if review_cycle_id:
            cur = await self.db.execute(
                "SELECT * FROM findings WHERE review_cycle_id = ? ORDER BY created_at",
                (review_cycle_id,))
        elif task_execution_id:
            cur = await self.db.execute(
                "SELECT f.* FROM findings f JOIN review_cycles c"
                " ON f.review_cycle_id = c.id WHERE c.task_execution_id = ?"
                " ORDER BY f.created_at", (task_execution_id,))
        else:
            cur = await self.db.execute("SELECT * FROM findings ORDER BY created_at")
        return [Finding(id=r["id"], review_cycle_id=r["review_cycle_id"],
                        severity=r["severity"], source=r["source"], file=r["file"],
                        line=r["line"], message=r["message"],
                        resolved=bool(r["resolved"]),
                        created_at=_parse_dt(r["created_at"]))
                for r in await cur.fetchall()]

    # -- quota -------------------------------------------------------------
    async def add_quota_observation(self, obs: QuotaObservation) -> None:
        await self.db.execute(
            "INSERT INTO quota_windows(id, provider, observed_at, reset_at, window_kind, note)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (obs.id, obs.provider, _dt(obs.observed_at),
             _dt(obs.reset_at) if obs.reset_at else None, obs.window, obs.note))
        await self.db.commit()

    async def latest_quota_observation(self, provider: str) -> QuotaObservation | None:
        cur = await self.db.execute(
            "SELECT * FROM quota_windows WHERE provider = ? ORDER BY observed_at DESC LIMIT 1",
            (provider,))
        row = await cur.fetchone()
        if not row:
            return None
        return QuotaObservation(id=row["id"], provider=row["provider"],
                                observed_at=_parse_dt(row["observed_at"]),
                                reset_at=_parse_dt(row["reset_at"]),
                                window=row["window_kind"], note=row["note"])
