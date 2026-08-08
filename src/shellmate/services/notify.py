"""Notification Router: channel-agnostic routing + message composition.

Channels are dumb pipes; everything here is plain text (every tier can render it).
"""

from __future__ import annotations

import logging
from datetime import datetime

from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import Run, Task
from shellmate.core.ports import Channel, Notification
from shellmate.services.bus import EventBus
from shellmate.services.display import usage_short

log = logging.getLogger(__name__)


def _short(run_id: str) -> str:
    return run_id.split("_", 1)[-1][:6]


class Notifier:
    def __init__(self, bus: EventBus) -> None:
        self.bus = bus
        self.channels: list[Channel] = []

    def add_channel(self, channel: Channel) -> None:
        self.channels.append(channel)

    async def notify(self, note: Notification) -> None:
        for channel in self.channels:
            try:
                await channel.notify(note)
            except Exception:  # noqa: BLE001 - one broken channel must not break the run
                log.exception("channel %s failed to deliver", channel.name)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.NOTIFICATION_SENT, run_id=note.run_id, task_id=note.task_id,
            data={"kind": note.kind, "text": note.text[:400]}))

    # -- composed messages -------------------------------------------------
    async def run_started(self, run: Run, task: Task) -> None:
        await self.notify(Notification(
            kind="info", run_id=run.id, task_id=task.id,
            text=f"▶ [{_short(run.id)}] started: {task.title}\n"
                 f"agent={run.agent} branch={run.branch} attempt={run.attempt}"))

    async def run_waiting_quota(self, run: Run, task: Task, resume_at: datetime | None,
                                summary: str) -> None:
        when = resume_at.strftime("%H:%M %Z") if resume_at else "unknown"
        await self.notify(Notification(
            kind="wait", run_id=run.id, task_id=task.id,
            text=f"⏸ [{_short(run.id)}] quota exhausted: {task.title}\n"
                 f"work saved ({summary}); auto-resume ~{when}"))

    async def run_question(self, run: Run, task: Task, prompt: str) -> None:
        await self.notify(Notification(
            kind="question", run_id=run.id, task_id=task.id,
            text=f"❓ [{_short(run.id)}] agent asks: {prompt}\n"
                 f"reply with: answer {run.id} <your answer>"))

    async def run_resumed(self, run: Run, task: Task) -> None:
        await self.notify(Notification(
            kind="resume", run_id=run.id, task_id=task.id,
            text=f"▶ [{_short(run.id)}] resumed: {task.title} (attempt {run.attempt})"))

    async def run_completed(self, run: Run, task: Task, summary: str) -> None:
        await self.notify(Notification(
            kind="done", run_id=run.id, task_id=task.id,
            text=f"✅ [{_short(run.id)}] completed: {task.title}\n"
                 f"branch {run.branch} · {summary} · {usage_short(run.usage)}"))

    async def run_published(self, run: Run, task: Task, summary: str,
                            pr_url: str | None) -> None:
        where = pr_url or f"branch {run.published_branch} (no PR url returned)"
        await self.notify(Notification(
            kind="done", run_id=run.id, task_id=task.id,
            text=f"🚀 [{_short(run.id)}] published: {task.title}\n"
                 f"{where}\n{summary} · {usage_short(run.usage)}"))

    async def run_failed(self, run: Run, task: Task, error: str) -> None:
        await self.notify(Notification(
            kind="fail", run_id=run.id, task_id=task.id,
            text=f"❌ [{_short(run.id)}] failed: {task.title}\n{error[:300]}"))

    async def run_cancelled(self, run: Run, task: Task) -> None:
        await self.notify(Notification(
            kind="info", run_id=run.id, task_id=task.id,
            text=f"⏹ [{_short(run.id)}] cancelled: {task.title}"))
