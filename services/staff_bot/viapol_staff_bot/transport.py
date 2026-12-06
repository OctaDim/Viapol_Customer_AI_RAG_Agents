import asyncio
import logging

import httpx
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError, TelegramServerError
from aiogram.methods import AnswerCallbackQuery, CreateForumTopic, EditMessageText, PinChatMessage, SendMessage, SendPhoto

from .settings import load

ROLE = "staff"
METHODS = {
    "answerCallbackQuery": AnswerCallbackQuery,
    "sendMessage": SendMessage,
    "sendPhoto": SendPhoto,
    "createForumTopic": CreateForumTopic,
    "editMessageText": EditMessageText,
    "pinChatMessage": PinChatMessage,
}
log = logging.getLogger(__name__)


class API:
    def __init__(self, client):
        self.client = client

    async def post(self, path, body=None, **options):
        response = await self.client.post(f"telegram/{ROLE}/{path}", json=body, **options)
        response.raise_for_status()
        return response.json()


async def receive(bot, api, *, poll_seconds, retry_seconds, request_timeout):
    offset = None
    while True:
        try:
            updates = await bot.get_updates(
                offset=offset,
                timeout=poll_seconds,
                request_timeout=poll_seconds + request_timeout,
                allowed_updates=["message", "callback_query"],
            )
            for update in updates:
                body = update.model_dump(mode="json", by_alias=True, exclude_none=True)
                result = await api.post("updates", body)
                if result.get("stored") is not True:
                    raise ValueError("API did not confirm persistence")
                offset = update.update_id + 1
        except (httpx.HTTPError, TelegramAPIError, ValueError):
            log.warning("Telegram input unavailable")
            await asyncio.sleep(retry_seconds)


async def report(api, path, receipt, retry_seconds):
    # After a known Telegram result, retry only its API receipt.
    while True:
        try:
            await api.post(path, receipt)
            return
        except httpx.HTTPStatusError as error:
            if error.response.status_code in {404, 409}:
                return
        except (httpx.TransportError, ValueError):
            pass
        log.warning("Delivery receipt pending")
        await asyncio.sleep(retry_seconds)


async def deliver_one(cmd, bot, api, *, retry_seconds, request_timeout):
    command_id = cmd["id"]
    receipt = {"lease": cmd["lease"]}
    permission = await api.post(f"{command_id}/begin", receipt)
    if not permission.get("send"):
        return
    try:
        method = METHODS[cmd["method"]](**cmd["args"])
        result = await bot(method, request_timeout=request_timeout)
        message_id = getattr(result, "message_id", None)
        if isinstance(message_id, int):
            receipt["message_id"] = message_id
        if cmd["method"] == "createForumTopic":
            receipt["thread"] = result.message_thread_id
    except TelegramBadRequest as error:
        text = str(error).casefold()
        deleted = ("message thread not found" in text or "topic_deleted" in text)
        unchanged = cmd["method"] == "editMessageText" and "message is not modified" in text
        missing = cmd["method"] in ("editMessageText", "pinChatMessage") and any(
            phrase in text for phrase in ("message to edit not found", "message to pin not found", "message_id_invalid")
        )
        if missing:
            receipt["outcome"] = "message_gone"
        elif not unchanged:
            receipt["outcome"] = "topic_gone" if deleted and cmd["args"].get("message_thread_id") else "retry"
    except (TelegramNetworkError, TelegramServerError, TimeoutError):
        receipt["outcome"] = "unknown"
    except (TelegramAPIError, ValueError, KeyError):
        receipt["outcome"] = "retry"
    action = "fail" if "outcome" in receipt else "ack"
    await report(api, f"{command_id}/{action}", receipt, retry_seconds)


async def deliver(bot, api, cfg):
    while True:
        try:
            wait_timeout = cfg["assignment_wait_seconds"] + cfg["request_timeout_seconds"]
            cmd = await api.post("next?wait=true", timeout=wait_timeout)
            if cmd:
                await deliver_one(cmd, bot, api, retry_seconds=cfg["retry_seconds"],
                                  request_timeout=cfg["request_timeout_seconds"])
            else:
                await asyncio.sleep(cfg["idle_poll_seconds"])
        except (httpx.HTTPError, ValueError):
            log.warning("Delivery API unavailable")
            await asyncio.sleep(cfg["retry_seconds"])


async def run():
    bootstrap = load()
    base_url = bootstrap.api_url + "/internal/"
    headers = {"Authorization": "Bearer " + bootstrap.service_token}
    async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=bootstrap.timeout) as client:
        while True:
            try:
                response = await client.get(f"transport/{ROLE}")
                response.raise_for_status()
                cfg = response.json()
                break
            except (httpx.HTTPError, ValueError):
                log.warning("Transport settings unavailable")
                await asyncio.sleep(bootstrap.retry)
        if cfg.get("mode", "long_polling") != "long_polling":
            raise SystemExit("This HTTP installation requires long polling")
        if cfg["delivery_concurrency"] < 1:
            raise SystemExit("delivery_concurrency must be positive")
        server = TelegramAPIServer.from_base(cfg["telegram_url"].rstrip("/"))
        session = AiohttpSession(api=server, timeout=cfg["request_timeout_seconds"])
        api = API(client)
        async with Bot(bootstrap.bot_token, session=session) as bot, asyncio.TaskGroup() as tasks:
            tasks.create_task(receive(
                bot, api, poll_seconds=cfg["poll_seconds"], retry_seconds=cfg["retry_seconds"],
                request_timeout=cfg["request_timeout_seconds"],
            ))
            for _ in range(cfg["delivery_concurrency"]):
                tasks.create_task(deliver(bot, api, cfg))
