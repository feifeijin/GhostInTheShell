"""Inbound command handling: the closed, parameterized verb set for channels.

Security stance (ARCHITECTURE.md §12.8): chat can steer runs — pause, resume,
cancel, answer — but can never inject free-form shell. Channels authenticate the
sender; this module decides what that sender may *do* (`services/identity.py`).

v0.3 adds `task`, which is different in kind from everything above it: steering work
someone already approved is not the same as creating it, because a prompt is an
instruction to an agent with write access to a repository. It therefore requires the
AUTHOR role, which no chat channel has by default.
"""

from __future__ import annotations

import logging

from shellmate.core import fsm
from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import DesiredState, Run, RunState, Task, TaskState
from shellmate.core.ports import InboundCommand, StateStore
from shellmate.services.bus import EventBus
from shellmate.services.display import usage_short
from shellmate.services.identity import VERB_ROLE, Denied, IdentityPolicy

log = logging.getLogger(__name__)

#: A chat message is not a design document. Long enough for a real instruction,
#: short enough that nobody pastes a novel into a Telegram box by accident.
MAX_GOAL = 2000

HELP = """ShellMate commands:
status                  overview of tasks and runs
tasks                   recent tasks
runs                    in-flight runs
pause <run>             pause a run at the next safe point
resume <run>            unpause a run
cancel <run>            cancel a run
answer <run> <text>     answer a waiting run's question
task <project> <goal>   queue new work            (needs the author role)
task <project> /<name>  queue a saved template    (needs the author role)
help                    this text
(<run> may be a unique id suffix, e.g. the 6 chars from notifications)"""


class CommandHandler:
    def __init__(self, store: StateStore, bus: EventBus,
                 identity: IdentityPolicy | None = None,
                 templates: dict[str, dict] | None = None) -> None:
        self.store = store
        self.bus = bus
        # No policy configured means the v0.1 behaviour for read/steer verbs and a
        # closed door for `task` — a daemon upgraded in place must not silently gain
        # a way for chat to create work.
        self.identity = identity or IdentityPolicy()
        self.templates = templates or {}

    async def handle(self, cmd: InboundCommand) -> str:
        await self.bus.publish(PlatformEvent(
            kind=EventKind.COMMAND_RECEIVED,
            data={"verb": cmd.verb, "args": cmd.args[:8], "channel": cmd.channel,
                  "sender": cmd.sender}))
        try:
            self.identity.authorize(cmd.channel, cmd.sender, cmd.verb)
        except Denied as denial:
            # Recorded, because a refused command from a chat surface is exactly the
            # kind of thing worth seeing in the log afterwards.
            await self.bus.publish(PlatformEvent(
                kind=EventKind.COMMAND_RECEIVED,
                data={"verb": cmd.verb, "channel": cmd.channel, "sender": cmd.sender,
                      "denied": str(denial)[:200]}))
            log.warning("denied %s from %s:%s", cmd.verb, cmd.channel, cmd.sender)
            return str(denial) if cmd.verb in VERB_ROLE else HELP
        try:
            handler = getattr(self, f"_cmd_{cmd.verb}", None)
            if handler is None:
                return HELP
            return await handler(cmd)
        except Exception as exc:  # noqa: BLE001 - a bad command must not break the channel
            log.exception("command failed: %s", cmd.raw)
            return f"command failed: {exc}"

    # -- verbs -------------------------------------------------------------
    async def _cmd_help(self, cmd: InboundCommand) -> str:
        return HELP

    async def _cmd_status(self, cmd: InboundCommand) -> str:
        tasks = await self.store.list_tasks()
        runs = await self.store.list_runs()
        by_task = {}
        for t in tasks:
            by_task.setdefault(t.state.value, 0)
            by_task[t.state.value] += 1
        lines = ["tasks: " + (", ".join(f"{k.lower()}={v}" for k, v in sorted(by_task.items()))
                              or "none")]
        active = [r for r in runs if r.state not in fsm.TERMINAL_STATES]
        if not active:
            lines.append("runs: none in flight")
        for r in active:
            extra = ""
            if r.state is RunState.WAITING_QUOTA and r.resume_at:
                extra = f" resume~{r.resume_at.strftime('%H:%M')}"
            if r.state is RunState.WAITING_INPUT and r.pending_question:
                extra = f" q: {r.pending_question[:60]}"
            lines.append(f"  {r.id} {r.state.value}{extra} · {usage_short(r.usage)}")
        return "\n".join(lines)

    async def _cmd_tasks(self, cmd: InboundCommand) -> str:
        tasks = await self.store.list_tasks()
        if not tasks:
            return "no tasks"
        return "\n".join(f"{t.id} [{t.state.value}] {t.title}" for t in tasks[-15:])

    async def _cmd_runs(self, cmd: InboundCommand) -> str:
        runs = [r for r in await self.store.list_runs()
                if r.state not in fsm.TERMINAL_STATES]
        if not runs:
            return "no runs in flight"
        return "\n".join(f"{r.id} {r.state.value} attempt={r.attempt}" for r in runs)

    async def _cmd_pause(self, cmd: InboundCommand) -> str:
        run = await self._find_run(cmd.args)
        run.desired_state = DesiredState.PAUSED
        await self.store.update_run(run)
        return f"pausing {run.id} at the next safe point"

    async def _cmd_resume(self, cmd: InboundCommand) -> str:
        run = await self._find_run(cmd.args)
        run.desired_state = DesiredState.ACTIVE
        if run.state is RunState.WAITING_QUOTA:
            run.resume_at = None  # human override: try now
        await self.store.update_run(run)
        return f"resuming {run.id}"

    async def _cmd_cancel(self, cmd: InboundCommand) -> str:
        run = await self._find_run(cmd.args)
        run.desired_state = DesiredState.CANCELLED
        await self.store.update_run(run)
        return f"cancelling {run.id}"

    async def _cmd_answer(self, cmd: InboundCommand) -> str:
        if len(cmd.args) < 2:
            return "usage: answer <run> <text>"
        run = await self._find_run(cmd.args[:1])
        answer = " ".join(cmd.args[1:])[:2000]
        run.answer = answer
        await self.store.update_run(run)
        return f"answer delivered to {run.id}"

    async def _cmd_task(self, cmd: InboundCommand) -> str:
        """Queue new work. AUTHOR only — see the module docstring."""
        if len(cmd.args) < 2:
            available = ", ".join(sorted(self.templates)) or "none configured"
            return (f"usage: task <project> <goal>\n"
                    f"   or: task <project> /<template>\n"
                    f"templates: {available}")

        project = await self.store.get_project(cmd.args[0])
        if project is None:
            names = ", ".join(p.name for p in await self.store.list_projects())
            return f"no project '{cmd.args[0]}' — known projects: {names or 'none'}"

        rest = " ".join(cmd.args[1:]).strip()
        if rest.startswith("/"):
            task = self._from_template(project.id, rest)
            if task is None:
                available = ", ".join(sorted(self.templates)) or "none configured"
                return f"no template '{rest[1:].split()[0]}' — have: {available}"
        else:
            goal = rest[:MAX_GOAL]
            task = Task(project_id=project.id, title=goal[:60], prompt=goal)

        await self.store.add_task(task)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.TASK_CREATED, task_id=task.id, project_id=project.id,
            data={"title": task.title, "channel": cmd.channel, "sender": cmd.sender}))
        return (f"queued {task.id} on '{project.name}'\n"
                f"{task.title}\n"
                f"it starts when capacity and quota allow")

    def _from_template(self, project_id: str, rest: str) -> Task | None:
        """`/<name> <subject>` — a saved prompt with the rest of the line appended.

        Templates exist so the useful chat command is short. Typing a careful prompt
        on a phone is how you get a careless prompt.
        """
        parts = rest[1:].split(maxsplit=1)
        spec = self.templates.get(parts[0])
        if spec is None:
            return None
        subject = (parts[1] if len(parts) > 1 else "").strip()[:MAX_GOAL]
        prompt = str(spec.get("prompt", ""))
        prompt = (prompt.replace("{subject}", subject) if "{subject}" in prompt
                  else (f"{prompt}\n\n{subject}" if subject else prompt))
        title = str(spec.get("title") or parts[0])
        if subject:
            title = f"{title}: {subject[:40]}"
        return Task(project_id=project_id, title=title[:80], prompt=prompt,
                    priority=int(spec.get("priority", 100)),
                    agent=spec.get("agent") or None,
                    base_ref=str(spec.get("base") or ""))

    # -- helpers -----------------------------------------------------------
    async def _find_run(self, args: list[str]) -> Run:
        if not args:
            raise ValueError("missing run id")
        ref = args[0]
        runs = await self.store.list_runs()
        matches = [r for r in runs if r.id == ref or r.id.endswith(ref)]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ValueError(f"no run matches '{ref}'")
        raise ValueError(f"'{ref}' is ambiguous ({len(matches)} matches); use the full id")


def parse_text_command(text: str, channel: str, sender: str) -> InboundCommand:
    """'/pause run_ab12' or 'pause run_ab12' -> InboundCommand."""
    raw = text.strip()
    body = raw[1:] if raw.startswith("/") else raw
    parts = body.split()
    verb = parts[0].lower() if parts else "help"
    return InboundCommand(verb=verb, args=parts[1:], raw=raw, channel=channel, sender=sender)


# Task-state import kept close to usage to avoid an unused-import lint in future edits.
_ = TaskState
