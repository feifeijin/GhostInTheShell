from __future__ import annotations

import asyncio
import json

import httpx

from shellmate.adapters.channels.telegram import TelegramChannel
from shellmate.core.ports import Notification


class FakeTelegram:
    """Simulates the Bot API via httpx.MockTransport."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.updates: list[dict] = []
        self._served = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sendMessage"):
            self.sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/getUpdates"):
            if not self._served:
                self._served = True
                return httpx.Response(200, json={"ok": True, "result": self.updates})
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(404)


def make_channel(fake: FakeTelegram, allowed=(42,)) -> TelegramChannel:
    return TelegramChannel("TOKEN", list(allowed),
                           transport=httpx.MockTransport(fake.handler))


async def test_notify_sends_to_every_allowed_chat():
    fake = FakeTelegram()
    ch = make_channel(fake, allowed=(42, 43))
    await ch.notify(Notification(text="hello there", kind="info"))
    chats = sorted(m["chat_id"] for m in fake.sent)
    assert chats == [42, 43]
    assert all(m["text"] == "hello there" for m in fake.sent)
    await ch._client.aclose()


async def test_poll_dispatches_allowed_and_drops_strangers():
    fake = FakeTelegram()
    fake.updates = [
        {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/status"}},   # stranger
        {"update_id": 2, "message": {"chat": {"id": 42}, "text": "/pause run_a"}},
    ]
    ch = make_channel(fake)
    seen = []

    async def on_command(cmd):
        seen.append((cmd.verb, cmd.args, cmd.sender))
        return "ok, paused"

    await ch._poll_once(on_command)
    assert seen == [("pause", ["run_a"], "42")]      # stranger never reached the handler
    assert fake.sent[-1]["chat_id"] == 42            # reply went to the sender
    assert fake.sent[-1]["text"] == "ok, paused"
    assert ch._offset == 3                            # both updates acknowledged
    await ch._client.aclose()


async def test_start_stop_lifecycle():
    fake = FakeTelegram()
    ch = make_channel(fake)
    await ch.start(lambda cmd: asyncio.sleep(0))
    await asyncio.sleep(0.05)
    await ch.stop()  # must cancel cleanly, no pending task warnings
