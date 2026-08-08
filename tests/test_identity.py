"""v0.3: who may do what, and queueing work from chat.

The whole point of this file is one distinction: **steering work someone already
approved is categorically different from creating it.** A compromised OPERATOR can
stop your sprint. A compromised AUTHOR can tell an agent with repository write
access to do anything at all.
"""

from __future__ import annotations

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.models import Project, TaskState
from shellmate.core.ports import InboundCommand
from shellmate.services.bus import EventBus
from shellmate.services.commands import CommandHandler
from shellmate.services.config import SAMPLE_CONFIG, Config, load_config
from shellmate.services.identity import (
    Denied,
    IdentityPolicy,
    Principal,
    Role,
    policy_from_config,
)

TEMPLATES = {
    "bug": {"title": "Bug", "priority": 10,
            "prompt": "Reproduce and fix this bug, then add a regression "
                      "test.\n\n{subject}"},
    "chore": {"prompt": "Routine maintenance."},
}


def cmd(verb, *args, channel="telegram", sender="123") -> InboundCommand:
    return InboundCommand(verb=verb, args=list(args), raw=verb,
                          channel=channel, sender=sender)


@pytest.fixture
async def handler(tmp_path):
    store = SqliteStore(str(tmp_path / "i.db"))
    await store.connect()
    await store.migrate()
    await store.upsert_project(Project(name="myapp", path=str(tmp_path)))

    def make(policy=None, templates=TEMPLATES):
        return CommandHandler(store, EventBus(store), identity=policy,
                              templates=templates)

    yield store, make
    await store.close()


# ── the role ladder ─────────────────────────────────────────────────────────
def test_roles_are_ordered_and_each_includes_the_one_below():
    assert Role.AUTHOR.allows(Role.OPERATOR) and Role.AUTHOR.allows(Role.OBSERVER)
    assert Role.OPERATOR.allows(Role.OBSERVER)
    assert not Role.OPERATOR.allows(Role.AUTHOR)
    assert not Role.OBSERVER.allows(Role.OPERATOR)


def test_an_unmapped_verb_is_denied_rather_than_allowed():
    """A new command must state its requirement, or it does not run."""
    assert not Principal("telegram", "1", Role.AUTHOR).may("rm_rf")


def test_the_cli_is_author_because_a_shell_already_is():
    policy = IdentityPolicy()
    assert policy.principal("cli", "local").role is Role.AUTHOR
    assert policy.principal("console", "local").role is Role.AUTHOR


def test_chat_defaults_to_operator_so_upgrading_breaks_nothing(handler):
    """The allowlist already meant 'I trust this person to steer my runs'."""
    policy = IdentityPolicy()
    assert policy.principal("telegram", "123").role is Role.OPERATOR
    policy.authorize("telegram", "123", "pause")       # does not raise


def test_queueing_work_needs_more_than_steering_it():
    policy = IdentityPolicy()
    with pytest.raises(Denied) as err:
        policy.authorize("telegram", "123", "task")
    assert "needs the author role" in str(err.value)
    assert "telegram:123" in str(err.value)            # what to add, exactly
    assert "shellmate.toml" in str(err.value)          # and where


def test_a_specific_sender_can_be_promoted():
    policy = IdentityPolicy(roles={"telegram:123": Role.AUTHOR})
    assert policy.principal("telegram", "123").role is Role.AUTHOR
    assert policy.principal("telegram", "999").role is Role.OPERATOR


def test_a_sender_can_also_be_demoted():
    policy = IdentityPolicy(roles={"telegram:999": Role.OBSERVER})
    with pytest.raises(Denied):
        policy.authorize("telegram", "999", "cancel")
    policy.authorize("telegram", "999", "status")      # reading is still fine


# ── config ──────────────────────────────────────────────────────────────────
def test_a_typo_in_a_role_name_raises_rather_than_defaulting():
    """Silently downgrading is a confusing outage; silently upgrading is worse."""
    with pytest.raises(ValueError, match="not a role"):
        policy_from_config({"roles": {"telegram:1": "admin"}})
    with pytest.raises(ValueError, match="not a role"):
        policy_from_config({"default_role": "superuser"})


def test_an_empty_config_is_the_safe_default():
    policy = policy_from_config({})
    assert policy.default_role is Role.OPERATOR
    with pytest.raises(Denied):
        policy.authorize("telegram", "1", "task")


def test_the_sample_config_documents_identity_and_templates():
    assert "[identity]" in SAMPLE_CONFIG
    assert "templates.bug" in SAMPLE_CONFIG
    assert "observer | operator | author" in SAMPLE_CONFIG


def test_config_round_trips_identity_and_templates(tmp_path):
    (tmp_path / "c.toml").write_text(
        'data_dir = "/tmp/x"\n'
        '[identity]\n'
        'default_role = "observer"\n'
        '[identity.roles]\n'
        '"telegram:123" = "author"\n'
        '[templates.bug]\n'
        'prompt = "fix it: {subject}"\n'
        'priority = 5\n')
    cfg = load_config(str(tmp_path / "c.toml"))
    assert cfg.identity.default_role == "observer"
    assert cfg.identity.roles == {"telegram:123": "author"}
    assert cfg.templates["bug"]["priority"] == 5

    policy = policy_from_config(cfg.identity.model_dump())
    assert policy.principal("telegram", "123").role is Role.AUTHOR
    assert policy.principal("telegram", "9").role is Role.OBSERVER


def test_identity_is_absent_from_a_default_config():
    assert Config().identity.default_role == "operator"
    assert Config().templates == {}


# ── the task verb ───────────────────────────────────────────────────────────
async def test_chat_cannot_queue_work_by_default(handler):
    store, make = handler
    out = await make().handle(cmd("task", "myapp", "delete", "everything"))
    assert "needs the author role" in out
    assert await store.list_tasks() == []


async def test_an_author_can_queue_work_from_chat(handler):
    store, make = handler
    policy = IdentityPolicy(roles={"telegram:123": Role.AUTHOR})
    out = await make(policy).handle(cmd("task", "myapp", "add", "rate", "limiting"))

    tasks = await store.list_tasks()
    assert len(tasks) == 1
    assert tasks[0].prompt == "add rate limiting"
    assert tasks[0].state is TaskState.PENDING
    assert tasks[0].id in out and "myapp" in out


async def test_the_denial_is_recorded_in_the_event_log(handler):
    """A refused command from a chat surface is exactly what you want to see later."""
    store, make = handler
    await make().handle(cmd("task", "myapp", "something"))
    denials = [e for e in await store.tail_events(10)
               if e.data.get("denied")]
    assert denials and denials[0].data["sender"] == "123"


async def test_an_unknown_project_lists_the_ones_that_exist(handler):
    _, make = handler
    policy = IdentityPolicy(roles={"telegram:123": Role.AUTHOR})
    out = await make(policy).handle(cmd("task", "nope", "do", "a", "thing"))
    assert "no project 'nope'" in out and "myapp" in out


async def test_task_with_no_goal_shows_the_usage_and_the_templates(handler):
    _, make = handler
    policy = IdentityPolicy(roles={"telegram:123": Role.AUTHOR})
    out = await make(policy).handle(cmd("task", "myapp"))
    assert "usage: task" in out
    assert "bug" in out and "chore" in out


async def test_a_very_long_goal_is_truncated_not_rejected(handler):
    store, make = handler
    policy = IdentityPolicy(roles={"telegram:123": Role.AUTHOR})
    await make(policy).handle(cmd("task", "myapp", "x" * 5000))
    assert len((await store.list_tasks())[0].prompt) == 2000


# ── templates ───────────────────────────────────────────────────────────────
async def test_a_template_substitutes_the_rest_of_the_line(handler):
    """Typing a careful prompt on a phone is how you get a careless prompt."""
    store, make = handler
    policy = IdentityPolicy(roles={"telegram:123": Role.AUTHOR})
    await make(policy).handle(cmd("task", "myapp", "/bug", "it", "500s", "on", "save"))

    task = (await store.list_tasks())[0]
    assert "Reproduce and fix this bug" in task.prompt
    assert task.prompt.endswith("it 500s on save")
    assert task.priority == 10                        # the template's, not the default
    assert task.title == "Bug: it 500s on save"


async def test_a_template_without_a_placeholder_appends_the_subject(handler):
    store, make = handler
    policy = IdentityPolicy(roles={"telegram:123": Role.AUTHOR})
    await make(policy).handle(cmd("task", "myapp", "/chore", "rotate", "the", "logs"))
    task = (await store.list_tasks())[0]
    assert task.prompt.startswith("Routine maintenance.")
    assert "rotate the logs" in task.prompt


async def test_a_template_can_be_used_with_no_subject_at_all(handler):
    store, make = handler
    policy = IdentityPolicy(roles={"telegram:123": Role.AUTHOR})
    await make(policy).handle(cmd("task", "myapp", "/chore"))
    task = (await store.list_tasks())[0]
    assert task.prompt == "Routine maintenance."
    assert task.title == "chore"


async def test_an_unknown_template_lists_the_real_ones(handler):
    store, make = handler
    policy = IdentityPolicy(roles={"telegram:123": Role.AUTHOR})
    out = await make(policy).handle(cmd("task", "myapp", "/nope", "x"))
    assert "no template 'nope'" in out and "bug" in out
    assert await store.list_tasks() == []


async def test_help_mentions_task_and_says_it_needs_the_role(handler):
    _, make = handler
    out = await make().handle(cmd("help"))
    assert "task <project> <goal>" in out
    assert "author role" in out
