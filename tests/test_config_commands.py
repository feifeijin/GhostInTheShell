from __future__ import annotations

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.events import EventKind
from shellmate.core.models import DesiredState, Project, Run, RunState, Task
from shellmate.core.ports import InboundCommand
from shellmate.services.bus import EventBus
from shellmate.services.commands import CommandHandler, parse_text_command
from shellmate.services.config import Config, load_config, write_sample_config


# -- config ------------------------------------------------------------------
def test_config_defaults_and_derived_paths():
    cfg = Config()
    assert cfg.max_concurrent == 2
    assert cfg.db_path.endswith("shellmate.db")
    assert cfg.transcripts_dir.endswith("transcripts")
    assert not cfg.telegram.enabled()


def test_config_loads_toml_and_env_token(tmp_path, monkeypatch):
    conf = tmp_path / "c.toml"
    conf.write_text(
        f'data_dir = "{tmp_path}"\nmax_concurrent = 5\n'
        '[telegram]\nallowed_chat_ids = [42]\n')
    monkeypatch.setenv("SHELLMATE_TELEGRAM_TOKEN", "tok-from-env")
    cfg = load_config(str(conf))
    assert cfg.max_concurrent == 5
    assert cfg.telegram.token == "tok-from-env"
    assert cfg.telegram.enabled()
    assert str(tmp_path) in cfg.db_path


def test_sample_config_is_loadable(tmp_path):
    target = tmp_path / "sub" / "config.toml"
    write_sample_config(target)
    assert target.exists()
    cfg = load_config(str(target))
    assert cfg.permission_mode == "acceptEdits"
    write_sample_config(target)  # second call must not clobber


def test_parse_text_command_slash_and_bare():
    c1 = parse_text_command("/pause run_ab 12", channel="telegram", sender="1")
    assert (c1.verb, c1.args) == ("pause", ["run_ab", "12"])
    c2 = parse_text_command("answer run_x use postgres", channel="cli", sender="local")
    assert c2.verb == "answer" and c2.args[0] == "run_x"
    assert parse_text_command("  ", channel="cli", sender="l").verb == "help"


# -- command handler ---------------------------------------------------------
@pytest.fixture
async def ctx(tmp_path):
    store = SqliteStore(str(tmp_path / "c.db"))
    await store.connect()
    await store.migrate()
    p = Project(name="p", path="/tmp/p")
    await store.upsert_project(p)
    t = Task(project_id=p.id, title="Fix parser", prompt="fix it")
    await store.add_task(t)
    r = Run(task_id=t.id, project_id=p.id, agent="mock", state=RunState.WAITING_INPUT,
            pending_question="Which DB?")
    await store.add_run(r)
    handler = CommandHandler(store, EventBus(store))
    yield store, handler, r
    await store.close()


def cmd(verb, *args):
    return InboundCommand(verb=verb, args=list(args), raw=f"{verb} {args}",
                          channel="test", sender="tester")


async def test_status_shows_waiting_run_and_question(ctx):
    store, handler, r = ctx
    out = await handler.handle(cmd("status"))
    assert "pending=1" in out
    assert r.id in out and "Which DB?" in out


async def test_answer_by_suffix_sets_answer_column(ctx):
    store, handler, r = ctx
    suffix = r.id[-6:]
    out = await handler.handle(cmd("answer", suffix, "use", "sqlite"))
    assert r.id in out
    assert (await store.get_run(r.id)).answer == "use sqlite"


async def test_pause_cancel_resume_set_desired_state(ctx):
    store, handler, r = ctx
    await handler.handle(cmd("pause", r.id))
    assert (await store.get_run(r.id)).desired_state is DesiredState.PAUSED
    await handler.handle(cmd("resume", r.id))
    assert (await store.get_run(r.id)).desired_state is DesiredState.ACTIVE
    await handler.handle(cmd("cancel", r.id))
    assert (await store.get_run(r.id)).desired_state is DesiredState.CANCELLED


async def test_resume_from_quota_wait_clears_resume_at(ctx):
    store, handler, r = ctx
    from datetime import timedelta

    from shellmate.core.events import utcnow
    fresh = await store.get_run(r.id)
    fresh.state = RunState.WAITING_QUOTA
    fresh.resume_at = utcnow() + timedelta(hours=4)
    await store.update_run(fresh)
    await handler.handle(cmd("resume", r.id))
    assert (await store.get_run(r.id)).resume_at is None  # human override: try now


async def test_unknown_verb_returns_help_and_bad_ref_fails_gracefully(ctx):
    store, handler, r = ctx
    assert "ShellMate commands" in await handler.handle(cmd("dance"))
    out = await handler.handle(cmd("pause", "nope"))
    assert "no run matches" in out
    events = await store.tail_events(20)
    assert any(e.kind == EventKind.COMMAND_RECEIVED for e in events)
