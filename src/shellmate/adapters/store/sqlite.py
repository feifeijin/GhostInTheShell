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
    Project,
    QuotaObservation,
    Run,
    RunState,
    Task,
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
            " base_branch, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(name) DO UPDATE SET path=excluded.path,"
            " default_agent=excluded.default_agent, gates=excluded.gates,"
            " publish=excluded.publish, remote=excluded.remote,"
            " base_branch=excluded.base_branch",
            (project.id, project.name, project.path, project.default_agent,
             json.dumps(project.gates), int(project.publish), project.remote,
             project.base_branch, _dt(project.created_at)))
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
                       created_at=_parse_dt(row["created_at"]))

    # -- tasks -------------------------------------------------------------
    async def add_task(self, task: Task) -> None:
        await self.db.execute(
            "INSERT INTO tasks(id, project_id, title, prompt, agent, priority, state,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task.id, task.project_id, task.title, task.prompt, task.agent, task.priority,
             task.state.value, _dt(task.created_at), _dt(task.updated_at)))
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
            "UPDATE tasks SET title=?, prompt=?, agent=?, priority=?, state=?, updated_at=?"
            " WHERE id=?",
            (task.title, task.prompt, task.agent, task.priority, task.state.value,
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
                    state=TaskState(row["state"]), created_at=_parse_dt(row["created_at"]),
                    updated_at=_parse_dt(row["updated_at"]))

    # -- runs --------------------------------------------------------------
    async def add_run(self, run: Run) -> None:
        await self.db.execute(
            "INSERT INTO runs(id, task_id, project_id, agent, state, desired_state, attempt,"
            " session_id, session_resumable, worktree_path, branch, resume_at,"
            " pending_question, answer, usage, budget, gate_retries, error,"
            " published_branch, pr_url, publish_attempts, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
            " created_at=?, updated_at=? WHERE id=?",
            row[1:] + (run.id,))
        await self.db.commit()

    async def get_run(self, run_id: str) -> Run | None:
        cur = await self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,))
        row = await cur.fetchone()
        return self._run(row) if row else None

    async def list_runs(self, states: list[RunState] | None = None,
                        task_id: str | None = None) -> list[Run]:
        query, params = "SELECT * FROM runs", []
        clauses = []
        if states:
            clauses.append(f"state IN ({','.join('?' * len(states))})")
            params.extend(s.value for s in states)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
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
                run.publish_attempts, _dt(run.created_at), _dt(run.updated_at))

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

    async def tail_events(self, n: int = 50, run_id: str | None = None) -> list[PlatformEvent]:
        if run_id:
            cur = await self.db.execute(
                "SELECT * FROM events WHERE run_id = ? ORDER BY id DESC LIMIT ?", (run_id, n))
        else:
            cur = await self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (n,))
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
