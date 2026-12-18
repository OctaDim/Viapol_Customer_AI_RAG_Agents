"""Exercise each bot with the dependencies installed for that service."""
import asyncio
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock

SERVICES = Path(__file__).resolve().parents[1] / "services"


async def check_poll_prefix(transport):
    from aiogram.types import Update
    from httpx import ConnectError
    offsets = []
    handled = []
    confirmed = None
    stored = set()

    def post(path, body=None):
        handled.append(body["update_id"])
        if handled == [20, 21]:
            raise ConnectError("offline")
        stored.add(body["update_id"])
        return {"stored": True}

    async def poll(**kwargs):
        nonlocal confirmed
        offset = kwargs["offset"]
        offsets.append(offset)
        if offset is not None:
            confirmed = offset
        if len(offsets) == 1:
            return [Update(update_id=20), Update(update_id=21), Update(update_id=22)]
        if len(offsets) == 3:
            return [Update(update_id=seq) for seq in (20, 21, 22) if seq >= confirmed]
        raise asyncio.CancelledError

    api = SimpleNamespace(post=AsyncMock(side_effect=post),
                          settings=AsyncMock(return_value={"poll_seconds": 1, "request_timeout_seconds": 1}))
    with TestCase().assertRaises(asyncio.CancelledError):
        await transport.receive(SimpleNamespace(get_updates=poll), api, retry_seconds=0)
    assert confirmed == 21
    assert stored == {20}
    with TestCase().assertRaises(asyncio.CancelledError):
        await transport.receive(SimpleNamespace(get_updates=poll), api, retry_seconds=0)
    assert offsets == [None, 21, None, 23]
    assert handled == [20, 21, 21, 22]
    assert stored == {20, 21, 22}


async def check_ack_retry(transport):
    from httpx import ConnectError
    sent = AsyncMock(return_value=True)
    operations = []

    async def post(path, body=None):
        operations.append(path)
        if path.endswith("/begin"):
            return {"send": True}
        if operations.count("42/ack") == 1:
            raise ConnectError("offline")
        return {"sent": True}

    command = {"id": 42, "lease": "test", "method": "sendMessage", "args": {"chat_id": 123, "text": "hello"}}
    await transport.deliver_one(command, sent, SimpleNamespace(post=post), retry_seconds=0, request_timeout=1)
    assert sent.await_count == 1
    assert operations == ["42/begin", "42/ack", "42/ack"]


async def check_webhook_switch(transport):
    url = f"https://example.test/telegram/webhook/{transport.ROLE}"
    target = {"target": url, "active": "", "secret": "synthetic-receiver", "fallback": False}
    active = target | {"active": url, "fallback": True}
    cfg = {"webhook": target, "request_timeout_seconds": 1, "poll_seconds": 0, "retry_seconds": 0}
    api = SimpleNamespace(post=AsyncMock(), settings=AsyncMock(return_value={"webhook": active}))
    bot = SimpleNamespace(set_webhook=AsyncMock(return_value=True),
                          get_webhook_info=AsyncMock(return_value=SimpleNamespace(
                              url=url, last_error_date=None, pending_update_count=1)),
                          delete_webhook=AsyncMock(return_value=True))

    await transport.webhook_cycle(bot, api, cfg)
    bot.set_webhook.assert_awaited_once_with(url=url, secret_token="synthetic-receiver",
        drop_pending_updates=False, allowed_updates=["message", "callback_query"], request_timeout=1)
    api.post.assert_awaited_with("webhook-state", {"action": "registered", "url": url})

    await transport.webhook_cycle(bot, api, cfg | {"webhook": active})
    bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False, request_timeout=1)
    api.post.assert_awaited_with("webhook-state", {"action": "fallback", "url": url})


async def check_webhook_removal_survives_lost_receipt(transport):
    url = f"https://example.test/telegram/webhook/{transport.ROLE}"
    active = {"target": url, "active": url, "secret": "synthetic-receiver", "fallback": True}
    cfg = {"webhook": active, "request_timeout_seconds": 1, "poll_seconds": 0, "retry_seconds": 0}
    restored = AsyncMock(return_value=cfg | {"webhook": active | {"fallback": False}})
    api = SimpleNamespace(post=AsyncMock(), settings=restored)
    bot = SimpleNamespace(get_webhook_info=AsyncMock(return_value=SimpleNamespace(
        url="", last_error_date=None, pending_update_count=0)), delete_webhook=AsyncMock())

    await transport.webhook_cycle(bot, api, cfg)

    bot.delete_webhook.assert_not_awaited()
    api.post.assert_awaited_once_with("webhook-state", {"action": "fallback", "url": url})


async def check_webhook_registration_remains_in_polling_until_confirmed(transport):
    url = f"https://example.test/telegram/webhook/{transport.ROLE}"
    state = {"target": url, "active": "", "secret": "synthetic-receiver", "fallback": False}
    cfg = {"webhook": state, "request_timeout_seconds": 1, "poll_seconds": 0, "retry_seconds": 0}
    api = SimpleNamespace(post=AsyncMock())
    bot = SimpleNamespace(set_webhook=AsyncMock(return_value=False),
                          get_webhook_info=AsyncMock(return_value=SimpleNamespace(url="")))

    assert await transport.webhook_cycle(bot, api, cfg)
    api.post.assert_awaited_once_with("webhook-state", {"action": "registration_failed", "url": url})

    api.post.reset_mock()
    assert not await transport.webhook_cycle(bot, api, cfg | {"webhook": state | {"active": url}})
    api.post.assert_awaited_once_with("webhook-state", {"action": "registration_lost", "url": url})


async def check_stale(transport):
    sent = AsyncMock()
    api = SimpleNamespace(post=AsyncMock(return_value={"send": False}))
    command = {"id": 42, "lease": "test", "method": "sendMessage", "args": {"chat_id": 123, "text": "hello"}}
    await transport.deliver_one(command, sent, api, retry_seconds=0, request_timeout=1)
    sent.assert_not_awaited()


async def check_uncertain(transport):
    sent = AsyncMock(side_effect=TimeoutError())
    api = SimpleNamespace(post=AsyncMock(return_value={"send": True}))
    command = {"id": 42, "lease": "test", "method": "sendMessage", "args": {"chat_id": 123, "text": "hello"}}
    await transport.deliver_one(command, sent, api, retry_seconds=0, request_timeout=1)
    sent.assert_awaited_once()
    api.post.assert_awaited_with("42/fail", {"lease": "test", "outcome": "unknown"})


async def check_unavailable_recipient(transport):
    args = {"chat_id": 700, "text": "hello", "message_thread_id": 4}
    method = transport.METHODS["sendMessage"](**args)
    command = {"id": 42, "lease": "test", "method": "sendMessage", "args": args}
    forbidden = transport.TelegramForbiddenError if transport.ROLE == "staff" else transport.TelegramAPIError
    failures = (
        (transport.TelegramBadRequest(method=method, message="Bad Request: message thread not found"), "topic_gone"),
        (forbidden(method=method, message="Forbidden: bot was blocked by the user"), "chat_unavailable"),
    )
    for telegram_error, staff_outcome in failures:
        api = SimpleNamespace(post=AsyncMock(return_value={"send": True}))
        await transport.deliver_one(command, AsyncMock(side_effect=telegram_error), api,
                                    retry_seconds=0, request_timeout=1)
        outcome = staff_outcome if transport.ROLE == "staff" else "retry"
        api.post.assert_awaited_with("42/fail", {"lease": "test", "outcome": outcome})


async def check_private_command_menu(transport):
    bot = SimpleNamespace(set_my_commands=AsyncMock())
    await transport.register_commands(bot, 2)
    menus = bot.set_my_commands.await_args_list
    expected = ["start", "cases"] if transport.ROLE == "public" else ["start"]
    assert len(menus) == (2 if transport.ROLE == "public" else 1)
    for menu in menus:
        assert [entry.command for entry in menu.args[0]] == expected
        assert menu.args[0][0].description.startswith("▶️ ")
        assert menu.kwargs["scope"].type == "all_private_chats"


CHECKS = {"prefix": check_poll_prefix, "ack_retry": check_ack_retry, "webhook_switch": check_webhook_switch,
          "webhook_lost_receipt": check_webhook_removal_survives_lost_receipt,
          "webhook_registration": check_webhook_registration_remains_in_polling_until_confirmed,
          "stale": check_stale, "uncertain": check_uncertain, "unavailable_recipient": check_unavailable_recipient,
          "private_commands": check_private_command_menu}

if __name__ == "__main__":
    import runpy
    role, service_copy, check = sys.argv[1:]
    sys.path.insert(0, service_copy)
    runpy.run_path(str(Path(service_copy) / "main.py"))
    if check != "import":
        transport = importlib.import_module(f"viapol_{role}_bot.transport")
        asyncio.run(CHECKS[check](transport))
else:
    import pytest

    @pytest.mark.parametrize("role", ["public", "staff"])
    @pytest.mark.parametrize("check", ["import", *CHECKS])
    def test_isolated_package(tmp_path, role, check):
        source = SERVICES / f"{role}_bot"
        python = os.getenv("VIAPOL_BOT_TEST_PYTHON") or source / ".venv/bin/python"
        if not Path(python).is_file():
            pytest.skip("Install the independent bot package or set VIAPOL_BOT_TEST_PYTHON")
        copied = tmp_path / "service"
        shutil.copytree(source, copied, ignore=shutil.ignore_patterns(".venv", "__pycache__", "*.local.toml"))
        subprocess.run([python, "-I", __file__, role, str(copied), check], cwd=tmp_path, check=True)
