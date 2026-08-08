"""Inbound command handling: the closed, parameterized verb set for channels.

Security stance (ARCHITECTURE.md §12.8): chat can steer runs — pause, resume,
cancel, answer — but can never inject free-form shell or arbitrary prompts into
privileged contexts. Channels authenticate senders before commands reach here.
"""

from __future__ import annotations

import logging

from shellmate.core import fsm
from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import DesiredState, Run, RunState, TaskState
from shellmate.core.ports import InboundCommand, StateStore
from shellmate.services.bus import EventBus
from shellmate.services.display import usage_short

log = logging.getLogger(__name__)

HELP = """ShellMate commands:
status                  overview of tasks and runs
tasks                   recent tasks
runs                    in-flight runs
pause <run>             pause a run at the next safe point
resume <run>            unpause a run
cancel <run>            cancel a run
answer <run> <text>     answer a waiting run's question
help                    this text
(<run> may be a unique id suffix, e.g. the 6 chars from notifications)"""


class CommandHandler:
    def __init__(self, store: StateStore, bus: EventBus) -> None:
        self.store = store
        self.bus = bus

    async def handle(self, cmd: InboundCommand) -> str:
        await self.bus.publish(PlatformEvent(
            kind=EventKind.COMMAND_RECEIVED,
            data={"verb": cmd.verb, "args": cmd.args[:8], "channel": cmd.channel,
                  "sender": cmd.sender}))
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
