"""REST /v1 + WebSocket. Uses FastAPI's TestClient against the real store and bus."""

from __future__ import annotations

import subprocess

import pytest
from fastapi.testclient import TestClient

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.api.app import create_app
from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import DesiredState, Project, Run, RunState, Task
from shellmate.services.bus import EventBus
from shellmate.services.config import ApiConfig


def _make_repo(repo) -> None:
    """Sync helper — keeps blocking git calls out of the async fixture."""
    repo.mkdir()
    for args in (["init", "-q"], ["symbolic-ref", "HEAD", "refs/heads/main"],
                 ["config", "user.name", "T"], ["config", "user.email", "t@t"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    (repo / "a.txt").write_text("a")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)


@pytest.fixture
async def api(tmp_path):
    repo = tmp_path / "proj"
    _make_repo(repo)

    store = SqliteStore(str(tmp_path / "api.db"))
    await store.connect()
    await store.migrate()
    bus = EventBus(store)
    app = create_app(store, bus, worktrees_dir=str(tmp_path / "wt"))
    yield TestClient(app), store, bus, str(repo)
    await store.close()


# -- health & projects -------------------------------------------------------
def test_healthz_reports_inflight_runs(api):
    client, *_ = api
    body = client.get("/healthz").json()
    assert body["ok"] is True and body["runs_in_flight"] == 0


def test_create_and_list_project(api):
    client, store, _, repo = api
    resp = client.post("/v1/projects", json={"path": repo, "gates": ["pytest -q"],
                                             "publish": True})
    assert resp.status_code == 201
    listed = client.get("/v1/projects").json()
    assert listed[0]["name"] == "proj" and listed[0]["publish"] is True


def test_create_project_rejects_non_repo(api, tmp_path):
    client, *_ = api
    bare = tmp_path / "notrepo"
    bare.mkdir()
    resp = client.post("/v1/projects", json={"path": str(bare)})
    assert resp.status_code == 400 and "git repository" in resp.json()["detail"]


# -- the headline use case ---------------------------------------------------
def test_submit_task_and_read_it_back(api):
    """ResumeSpy's path: POST a task, poll it, get the run and its PR url."""
    client, store, _, repo = api
    client.post("/v1/projects", json={"path": repo})
    resp = client.post("/v1/tasks", json={"project": "proj", "prompt": "add caching",
                                          "title": "Caching", "priority": 5})
    assert resp.status_code == 201
    task = resp.json()
    assert task["state"] == "PENDING" and task["priority"] == 5

    detail = client.get(f"/v1/tasks/{task['id']}").json()
    assert detail["runs"] == []
    assert client.get("/v1/tasks?state=PENDING").json()[0]["id"] == task["id"]


def test_submit_task_to_unknown_project_is_404(api):
    client, *_ = api
    assert client.post("/v1/tasks", json={"project": "nope", "prompt": "x"}).status_code == 404


async def test_run_detail_exposes_pr_url_and_events(api):
    client, store, _, repo = api
    project = Project(name="p", path=repo)
    await store.upsert_project(project)
    task = Task(project_id=project.id, title="t", prompt="p")
    await store.add_task(task)
    run = Run(task_id=task.id, project_id=project.id, agent="mock",
              pr_url="https://github.com/acme/app/pull/3",
              published_branch="agent/thing-abc123")
    await store.add_run(run)
    await store.append_event(PlatformEvent(kind=EventKind.RUN_STATE, run_id=run.id,
                                           data={"to": "RUNNING"}))
    body = client.get(f"/v1/runs/{run.id}").json()
    assert body["pr_url"].endswith("/pull/3")
    assert body["published_branch"] == "agent/thing-abc123"
    assert body["events"][-1]["kind"] == EventKind.RUN_STATE


def test_unknown_run_is_404(api):
    client, *_ = api
    assert client.get("/v1/runs/run_nope").status_code == 404


# -- steering shares the chat command handler --------------------------------
async def test_pause_and_cancel_write_desired_state(api):
    client, store, _, repo = api
    project = Project(name="p", path=repo)
    await store.upsert_project(project)
    task = Task(project_id=project.id, title="t", prompt="p")
    await store.add_task(task)
    run = Run(task_id=task.id, project_id=project.id, agent="mock")
    await store.add_run(run)

    assert client.post(f"/v1/runs/{run.id}/pause").status_code == 200
    assert (await store.get_run(run.id)).desired_state is DesiredState.PAUSED
    client.post(f"/v1/runs/{run.id}/resume")
    assert (await store.get_run(run.id)).desired_state is DesiredState.ACTIVE
    client.post(f"/v1/runs/{run.id}/cancel")
    assert (await store.get_run(run.id)).desired_state is DesiredState.CANCELLED


async def test_answer_delivers_text_to_a_waiting_run(api):
    client, store, _, repo = api
    project = Project(name="p", path=repo)
    await store.upsert_project(project)
    task = Task(project_id=project.id, title="t", prompt="p")
    await store.add_task(task)
    run = Run(task_id=task.id, project_id=project.id, agent="mock",
              state=RunState.WAITING_INPUT, pending_question="which db?")
    await store.add_run(run)
    resp = client.post(f"/v1/runs/{run.id}/answer", json={"text": "use sqlite"})
    assert resp.status_code == 200
    assert (await store.get_run(run.id)).answer == "use sqlite"


def test_steering_unknown_run_is_404(api):
    client, *_ = api
    assert client.post("/v1/runs/run_missing/pause").status_code == 404


# -- auth --------------------------------------------------------------------
@pytest.fixture
async def secured(tmp_path):
    """An API that requires a bearer token. Store is closed on teardown — a leaked
    aiosqlite connection keeps a non-daemon thread alive and hangs the whole run."""
    store = SqliteStore(str(tmp_path / "auth.db"))
    await store.connect()
    await store.migrate()
    yield TestClient(create_app(store, EventBus(store), token="s3cret"))
    await store.close()


def test_token_is_enforced_when_configured(secured):
    assert secured.get("/v1/projects").status_code == 401
    assert secured.get("/v1/projects",
                       headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert secured.get("/v1/projects",
                       headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert secured.get("/healthz").status_code == 200  # health is unauthenticated


def test_offloopback_without_token_is_refused():
    """The API must not silently expose itself to the network."""
    assert ApiConfig(enabled=True, host="0.0.0.0").validate_exposure() is not None
    assert ApiConfig(enabled=True, host="0.0.0.0", token="t").validate_exposure() is None
    assert ApiConfig(enabled=True, host="127.0.0.1").validate_exposure() is None
    assert ApiConfig(enabled=False, host="0.0.0.0").validate_exposure() is None


# -- websocket ---------------------------------------------------------------
def test_websocket_streams_live_events(api):
    """Submitting over REST must show up on the stream — the dashboard/webhook path."""
    client, store, bus, repo = api
    client.post("/v1/projects", json={"path": repo})
    with client.websocket_connect("/v1/events/stream") as ws:
        client.post("/v1/tasks", json={"project": "proj", "prompt": "streamed task"})
        received = ws.receive_json()
        assert received["kind"] == EventKind.TASK_CREATED
        assert received["data"]["via"] == "api"


def test_websocket_rejects_bad_token(secured):
    from starlette.websockets import WebSocketDisconnect as WSDisconnect

    with pytest.raises(WSDisconnect) as err:
        with secured.websocket_connect("/v1/events/stream?token=wrong"):
            pass
    assert err.value.code == 4401
