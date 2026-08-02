"""Telegram channel: outbound notifications + inbound long-poll commands.

Security: a hard chat-id allowlist. Messages from anyone else are logged and
dropped — never answered, so the bot doesn't confirm its own existence to
strangers. All rendering is plain text (no parse_mode escaping hazards).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import httpx

from shellmate.core.ports import InboundCommand, Notification
from shellmate.services.commands import parse_text_command

log = logging.getLogger(__name__)

POLL_TIMEOUT_S = 25


class TelegramChannel:
    name = "telegram"
    tier = "markdown"

    def __init__(self, token: str, allowed_chat_ids: list[int],
                 base_url: str = "https://api.telegram.org",
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.allowed = set(allowed_chat_ids)
        self._api = f"{base_url}/bot{token}"
        self._client = httpx.AsyncClient(timeout=POLL_TIMEOUT_S + 10, transport=transport)
        self._poll_task: asyncio.Task | None = None
        self._offset: int | None = None

    # -- outbound ----------------------------------------------------------
    async def notify(self, note: Notification) -> None:
        for chat_id in self.allowed:
            await self._send(chat_id, note.text)

    async def _send(self, chat_id: int, text: str) -> None:
        try:
            resp = await self._client.post(f"{self._api}/sendMessage",
                                           json={"chat_id": chat_id, "text": text[:4000]})
            if resp.status_code != 200:
                log.warning("telegram sendMessage %s: %s", resp.status_code, resp.text[:200])
        except httpx.HTTPError as exc:
            log.warning("telegram send failed: %s", exc)

    # -- inbound -----------------------------------------------------------
    async def start(self, on_command: Callable) -> None:
        self._poll_task = asyncio.create_task(self._poll_loop(on_command),
                                              name="telegram-poll")

    async def stop(self) -> None:
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        await self._client.aclose()

    async def _poll_loop(self, on_command: Callable) -> None:
        while True:
            try:
                handled = await self._poll_once(on_command)
                # Long-polling normally blocks ~25s server-side. If the API answers
                # instantly with nothing (tests, outages, proxies), yield — never
                # hot-spin the event loop.
                await asyncio.sleep(0 if handled else 0.5)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - polling must survive network weather
                log.exception("telegram poll error; backing off")
                await asyncio.sleep(3)

    async def _poll_once(self, on_command: Callable) -> int:
        params = {"timeout": POLL_TIMEOUT_S}
        if self._offset is not None:
            params["offset"] = self._offset
        resp = await self._client.get(f"{self._api}/getUpdates", params=params)
        resp.raise_for_status()
        handled = 0
        for update in resp.json().get("result", []):
            self._offset = update["update_id"] + 1
            message = update.get("message") or {}
            chat_id = (message.get("chat") or {}).get("id")
            text = message.get("text")
            if chat_id is None or not text:
                continue
            if chat_id not in self.allowed:
                log.warning("dropping message from non-allowlisted chat %s", chat_id)
                continue
            cmd: InboundCommand = parse_text_command(text, channel=self.name,
                                                     sender=str(chat_id))
            reply = await on_command(cmd)
            handled += 1
            if reply:
                await self._send(chat_id, reply)
        return handled
