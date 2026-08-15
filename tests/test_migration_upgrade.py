"""Upgrading a database that already has data in it.

Every other test starts from an empty database, so they all exercise the migration
set as a *whole* and none of them exercises the thing that actually happens on a
running install: a database built by an older version, with real rows in it, meeting
six new `ALTER TABLE`s at daemon start.

That is the one failure that would be discovered at the worst moment — the daemon
refusing to start, on a machine with real history in it — so it is pinned here.

Two properties matter:

* **Old rows survive.** A task's prompt, a project's gates: still there afterwards.
* **New capabilities default to off.** Upgrading must never silently grant ShellMate
  a permission the operator did not ask for. Auto-merge, CI watching and the
  approval gate all arrive switched off.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

import pytest

import shellmate.adapters.store.sqlite as sqlite_module
from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.models import MergePolicy

REAL_MIGRATIONS = Path(str(sqlite_module.MIGRATIONS_DIR))
ALL_VERSIONS = sorted(int(p.name.split("_")[0]) for p in REAL_MIGRATIONS.glob("*.sql"))


@pytest.fixture
def migrations_at(tmp_path, monkeypatch):
    """Point the store at a truncated copy of the migration set."""
    def use(up_to: int) -> None:
        target = tmp_path / f"migrations_{up_to}"
        target.mkdir(exist_ok=True)
        for path in REAL_MIGRATIONS.glob("*.sql"):
            if int(path.name.split("_")[0]) <= up_to:
                shutil.copy(path, target / path.name)
        monkeypatch.setattr(sqlite_module, "MIGRATIONS_DIR", target)
    return use


async def _version(store: SqliteStore) -> int:
    cur = await store.db.execute("SELECT MAX(version) AS v FROM schema_migrations")
    return (await cur.fetchone())["v"]


async def _seed_v02_rows(store: SqliteStore) -> None:
    """Insert with the column list v0.2 actually had.

    Deliberately raw SQL: using today's `upsert_project` would write columns that do
    not exist yet, which is not what happened on anyone's machine.
    """
    now = datetime.now().astimezone().isoformat()
    await store.db.execute(
        "INSERT INTO projects(id, name, path, default_agent, gates, publish, remote,"
        " base_branch, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("proj_old", "resumespyweb", "/repos/app", "claude-code",
         json.dumps(["npm run build"]), 1, "origin", None, now))
    await store.db.execute(
        "INSERT INTO tasks(id, project_id, title, prompt, agent, priority, state,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("task_old", "proj_old", "Add a Tools link", "the original goal", None,
         100, "COMPLETED", now, now))
    await store.db.commit()


async def test_a_populated_v02_database_upgrades_cleanly(tmp_path, migrations_at):
    db = str(tmp_path / "shellmate.db")

    migrations_at(3)                     # the last v0.2 migration
    store = SqliteStore(db)
    await store.connect()
    await store.migrate()
    assert await _version(store) == 3
    await _seed_v02_rows(store)
    await store.close()

    migrations_at(max(ALL_VERSIONS))     # what the daemon ships today
    store = SqliteStore(db)
    await store.connect()
    await store.migrate()
    assert await _version(store) == max(ALL_VERSIONS)

    project = await store.get_project("resumespyweb")
    task = await store.get_task("task_old")
    assert project is not None and task is not None
    assert project.gates == ["npm run build"]        # the operator's own config
    assert task.prompt == "the original goal"        # and their words
    await store.close()


async def test_upgrading_never_switches_a_new_capability_on(tmp_path, migrations_at):
    """Every one of these lets ShellMate act more autonomously. An upgrade must not
    grant a permission the operator never asked for."""
    db = str(tmp_path / "shellmate.db")

    migrations_at(3)
    store = SqliteStore(db)
    await store.connect()
    await store.migrate()
    await _seed_v02_rows(store)
    await store.close()

    migrations_at(max(ALL_VERSIONS))
    store = SqliteStore(db)
    await store.connect()
    await store.migrate()

    project = await store.get_project("resumespyweb")
    assert project.merge_policy is MergePolicy.MANUAL   # never auto-merge
    assert project.ci_watch is False                    # never queue work unasked
    assert project.require_approval is False            # behaviour unchanged
    assert (await store.get_task("task_old")).base_ref == ""   # still branches HEAD
    # A budget is a ceiling, but arriving at one by upgrading would stop work that
    # was queued on the understanding there wasn't one. Opting in is the operator's
    # move, made in their config file.
    assert (await store.get_task("task_old")).max_tokens is None
    await store.close()


async def test_migrating_twice_changes_nothing(tmp_path, migrations_at):
    """The daemon migrates on every start, not only on upgrade."""
    db = str(tmp_path / "shellmate.db")
    migrations_at(max(ALL_VERSIONS))
    store = SqliteStore(db)
    await store.connect()
    await store.migrate()
    first = await _version(store)
    await store.migrate()
    await store.migrate()
    assert await _version(store) == first
    await store.close()


@pytest.mark.parametrize("start", ALL_VERSIONS)
async def test_every_intermediate_version_can_reach_the_present(
        tmp_path, migrations_at, start):
    """Not everyone upgrades from the version before this one.

    A migration that only works when applied immediately after its predecessor is a
    migration that breaks for whoever skipped a release.
    """
    db = str(tmp_path / f"from_{start}.db")
    migrations_at(start)
    store = SqliteStore(db)
    await store.connect()
    await store.migrate()
    await store.close()

    migrations_at(max(ALL_VERSIONS))
    store = SqliteStore(db)
    await store.connect()
    await store.migrate()
    assert await _version(store) == max(ALL_VERSIONS)
    await store.close()
