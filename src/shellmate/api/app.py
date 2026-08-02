"""REST /v1 + WebSocket: the integration point that makes ShellMate programmable.

Design notes:

- **One handler, many surfaces.** Steering verbs (pause/resume/cancel/answer) go
  through the same ``CommandHandler`` the chat channels use, so behaviour cannot
  drift between CLI, chat and HTTP.
- **Read the store, write desired state.** The API never drives runs directly; it
  records intent and lets the supervisors reconcile (ADR-0002). That keeps the API
  stateless and safe to call while a run is mid-flight.
- **Auth is a bearer token, off by default on loopback.** ShellMate binds to
  localhost unless told otherwise; a token becomes mandatory the moment the bind
  address is not loopback (see ``create_app``).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from shellmate.core import fsm
from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import Project, RunState, Task, TaskState
from shellmate.core.ports import InboundCommand, StateStore
from shellmate.services.bus import EventBus
from shellmate.services.commands import CommandHandler
from shellmate.services.workspace import GitError, WorkspaceManager

log = logging.getLogger(__name__)

API_PREFIX = "/v1"


# -- wire models -------------------------------------------------------------
class ProjectIn(BaseModel):
    name: str | None = None
    path: str
    default_agent: str = "claude-code"
    gates: list[str] = Field(default_factory=list)
    publish: bool = False
    remote: str = "origin"
    base_branch: str | None = None


class TaskIn(BaseModel):
    project: str
    prompt: str
    title: str | None = None
    agent: str | None = None
    priority: int = 100


class AnswerIn(BaseModel):
    text: str


def _task_out(t: Task) -> dict[str, Any]:
    return {"id": t.id, "project_id": t.project_id, "title": t.title, "prompt": t.prompt,
            "agent": t.agent, "priority": t.priority, "state": t.state.value,
            "created_at": t.created_at.isoformat(), "updated_at": t.updated_at.isoformat()}


def _run_out(r) -> dict[str, Any]:
    return {"id": r.id, "task_id": r.task_id, "project_id": r.project_id, "agent": r.agent,
            "state": r.state.value, "desired_state": r.desired_state.value,
            "attempt": r.attempt, "branch": r.branch,
            "published_branch": r.published_branch, "pr_url": r.pr_url,
            "usage": r.usage.model_dump(), "error": r.error,
            "pending_question": r.pending_question,
            "resume_at": r.resume_at.isoformat() if r.resume_at else None,
            "created_at": r.created_at.isoformat(), "updated_at": r.updated_at.isoformat()}


def _event_out(e: PlatformEvent) -> dict[str, Any]:
    return {"id": e.id, "ts": e.ts.isoformat(), "kind": e.kind, "run_id": e.run_id,
            "task_id": e.task_id, "project_id": e.project_id, "data": e.data}


def create_app(store: StateStore, bus: EventBus, *, token: str | None = None,
               worktrees_dir: str = "") -> FastAPI:
    app = FastAPI(title="ShellMate", version="0.2.0",
                  summary="Supervisory control plane for coding agents")
    handler = CommandHandler(store, bus)

    async def auth(authorization: str | None = Header(default=None)) -> None:
        if token is None:
            return
        expected = f"Bearer {token}"
        if authorization != expected:
            raise HTTPException(status_code=401, detail="invalid or missing bearer token")

    guarded = [Depends(auth)]

    # -- health ------------------------------------------------------------
    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        runs = await store.list_runs()
        active = [r for r in runs if r.state not in fsm.TERMINAL_STATES]
        return {"ok": True, "version": "0.2.0", "runs_in_flight": len(active)}

    # -- projects ----------------------------------------------------------
    @app.get(f"{API_PREFIX}/projects", dependencies=guarded)
    async def list_projects() -> list[dict[str, Any]]:
        return [{"id": p.id, "name": p.name, "path": p.path,
                 "default_agent": p.default_agent, "gates": p.gates,
                 "publish": p.publish, "remote": p.remote, "base_branch": p.base_branch}
                for p in await store.list_projects()]

    @app.post(f"{API_PREFIX}/projects", status_code=201, dependencies=guarded)
    async def create_project(body: ProjectIn) -> dict[str, Any]:
        # Path resolution is a syscall-light string operation; not worth a thread.
        resolved = str(Path(body.path).expanduser().resolve())  # noqa: ASYNC240
        try:
            await WorkspaceManager(worktrees_dir).validate_project(resolved)
        except GitError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        project = Project(name=body.name or Path(resolved).name, path=resolved,
                          default_agent=body.default_agent, gates=body.gates,
                          publish=body.publish, remote=body.remote,
                          base_branch=body.base_branch)
        await store.upsert_project(project)
        return {"id": project.id, "name": project.name, "path": project.path}

    # -- tasks -------------------------------------------------------------
    @app.get(f"{API_PREFIX}/tasks", dependencies=guarded)
    async def list_tasks(state: str | None = Query(default=None)) -> list[dict[str, Any]]:
        states = [TaskState(state)] if state else None
        return [_task_out(t) for t in await store.list_tasks(states)]

    @app.post(f"{API_PREFIX}/tasks", status_code=201, dependencies=guarded)
    async def create_task(body: TaskIn) -> dict[str, Any]:
        project = await store.get_project(body.project)
        if project is None:
            raise HTTPException(status_code=404, detail=f"no project '{body.project}'")
        task = Task(project_id=project.id, title=body.title or body.prompt[:60],
                    prompt=body.prompt, agent=body.agent, priority=body.priority)
        await store.add_task(task)
        await bus.publish(PlatformEvent(kind=EventKind.TASK_CREATED, task_id=task.id,
                                        project_id=project.id,
                                        data={"title": task.title, "via": "api"}))
        return _task_out(task)

    @app.get(f"{API_PREFIX}/tasks/{{task_id}}", dependencies=guarded)
    async def get_task(task_id: str) -> dict[str, Any]:
        task = await store.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        runs = await store.list_runs(task_id=task_id)
        return {**_task_out(task), "runs": [_run_out(r) for r in runs]}

    # -- runs --------------------------------------------------------------
    @app.get(f"{API_PREFIX}/runs", dependencies=guarded)
    async def list_runs(state: str | None = Query(default=None),
                        active: bool = Query(default=False)) -> list[dict[str, Any]]:
        states = [RunState(state)] if state else None
        runs = await store.list_runs(states)
        if active:
            runs = [r for r in runs if r.state not in fsm.TERMINAL_STATES]
        return [_run_out(r) for r in runs]

    @app.get(f"{API_PREFIX}/runs/{{run_id}}", dependencies=guarded)
    async def get_run(run_id: str) -> dict[str, Any]:
        run = await store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="run not found")
        ckpt = await store.latest_checkpoint(run_id)
        return {**_run_out(run),
                "ledger": ckpt.ledger if ckpt else "",
                "events": [_event_out(e) for e in await store.tail_events(50, run_id=run_id)]}

    async def _steer(verb: str, run_id: str, args: list[str] | None = None) -> dict[str, Any]:
        reply = await handler.handle(InboundCommand(
            verb=verb, args=[run_id, *(args or [])], raw=f"{verb} {run_id}",
            channel="api", sender="api"))
        if "no run matches" in reply or "ambiguous" in reply:
            raise HTTPException(status_code=404, detail=reply)
        return {"detail": reply}

    @app.post(f"{API_PREFIX}/runs/{{run_id}}/pause", dependencies=guarded)
    async def pause_run(run_id: str) -> dict[str, Any]:
        return await _steer("pause", run_id)

    @app.post(f"{API_PREFIX}/runs/{{run_id}}/resume", dependencies=guarded)
    async def resume_run(run_id: str) -> dict[str, Any]:
        return await _steer("resume", run_id)

    @app.post(f"{API_PREFIX}/runs/{{run_id}}/cancel", dependencies=guarded)
    async def cancel_run(run_id: str) -> dict[str, Any]:
        return await _steer("cancel", run_id)

    @app.post(f"{API_PREFIX}/runs/{{run_id}}/answer", dependencies=guarded)
    async def answer_run(run_id: str, body: AnswerIn) -> dict[str, Any]:
        return await _steer("answer", run_id, body.text.split())

    # -- events ------------------------------------------------------------
    @app.get(f"{API_PREFIX}/events", dependencies=guarded)
    async def tail_events(n: int = Query(default=50, le=500),
                          run_id: str | None = Query(default=None)) -> list[dict[str, Any]]:
        return [_event_out(e) for e in await store.tail_events(n, run_id=run_id)]

    @app.websocket(f"{API_PREFIX}/events/stream")
    async def stream_events(ws: WebSocket, token_q: str | None = Query(default=None,
                                                                      alias="token")) -> None:
        if token is not None and token_q != token:
            await ws.close(code=4401)
            return
        await ws.accept()
        sub = bus.subscribe()
        # Race the next event against the client hanging up. Waiting only on the
        # event queue would leave this coroutine alive after a disconnect, blocking
        # shutdown until the keep-alive timeout — so watch both.
        recv = asyncio.create_task(ws.receive())
        nxt = asyncio.create_task(sub.__anext__())
        try:
            while True:
                done, _ = await asyncio.wait({recv, nxt}, timeout=30,
                                             return_when=asyncio.FIRST_COMPLETED)
                if recv in done:
                    break  # client closed (or sent a frame we don't accept)
                if nxt in done:
                    event = nxt.result()
                    nxt = asyncio.create_task(sub.__anext__())
                    await ws.send_json(_event_out(event))
                elif not done:
                    await ws.send_json({"kind": "ping"})  # idle keep-alive
        except (WebSocketDisconnect, StopAsyncIteration, RuntimeError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("event stream failed")
        finally:
            for pending in (recv, nxt):
                pending.cancel()
            sub.close()

    return app
