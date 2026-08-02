"""Console channel: notifications to the daemon log. Always on; the dev channel."""

from __future__ import annotations

import logging

from shellmate.core.ports import Notification

log = logging.getLogger("shellmate.notify")


class ConsoleChannel:
    name = "console"
    tier = "text"

    async def start(self, on_command) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def notify(self, note: Notification) -> None:
        log.info("[%s] %s", note.kind, note.text.replace("\n", " | "))
