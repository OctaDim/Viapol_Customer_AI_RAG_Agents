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

    def post(path, body=None):
        handled.append(body["update_id"])
        if handled == [20, 21]:
            raise ConnectError("offline")
        return {"stored": True}

    async def poll(**kwargs):
        offsets.append(kwargs["offset"])
        if len(offsets) == 1:
            return [Update(update_id=20), Update(update_id=21), Update(update_id=22)]
        if len(offsets) == 2:
            return [Update(update_id=21), Update(update_id=22)]
        raise asyncio.CancelledError

    api = SimpleNamespace(post=AsyncMock(side_effect=post))
    with TestCase().assertRaises(asyncio.CancelledError):
        await transport.receive(SimpleNamespace(get_updates=poll), api,
                                poll_seconds=1, retry_seconds=0, request_timeout=1)
    assert offsets == [None, 21, 23]
    assert handled == [20, 21, 21, 22]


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


CHECKS = {"prefix": check_poll_prefix, "ack_retry": check_ack_retry,
          "stale": check_stale, "uncertain": check_uncertain}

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
