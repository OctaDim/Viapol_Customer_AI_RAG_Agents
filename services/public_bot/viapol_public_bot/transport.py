import asyncio
import logging

import httpx
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramServerError,
)
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageText,
    SendMessage,
    SendMessageDraft,
    SendPhoto,
)
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats

from .settings import load

ROLE = "public"
METHODS = {
    "answerCallbackQuery": AnswerCallbackQuery,
    "deleteMessage": DeleteMessage,
    "editMessageText": EditMessageText,
    "sendMessage": SendMessage,
    "sendMessageDraft": SendMessageDraft,
    "sendPhoto": SendPhoto,
}
PHOTO_LOAD_ERRORS = (
    "failed to get http url content", "wrong type of the web page content", "wrong type of web page content",
    "wrong file identifier/http url specified", "webpage_curl_failed", "image_process_failed", "photo_invalid_dimensions",
)
log = logging.getLogger(__name__)


class API:
    def __init__(self, client):
        self.client = client

    async def settings(self):
        response = await self.client.get(f"transport/{ROLE}")
        response.raise_for_status()
        return response.json()

    async def post(self, path, body=None, **options):
        response = await self.client.post(f"telegram/{ROLE}/{path}", json=body, **options)
        response.raise_for_status()
        return response.json()


async def observe_webhook(bot, api, url, timeout):
    info = await bot.get_webhook_info(request_timeout=timeout)
    if info.url == url:
        last_error = int(info.last_error_date.timestamp()) if info.last_error_date else 0
        await api.post("webhook-state", {
            "action": "observed", "url": url, "last_error": last_error,
            "pending": info.pending_update_count,
        })
    return info.url


async def remove_webhook(bot, api, cfg, action, active):
    if not await bot.delete_webhook(drop_pending_updates=False, request_timeout=cfg["request_timeout_seconds"]):
        raise ValueError("Telegram did not confirm webhook removal")
    await report(api, "webhook-state", {"action": action, "url": active}, cfg["retry_seconds"])


async def webhook_cycle(bot, api, cfg):
    state = cfg["webhook"]
    target, active = state["target"], state["active"]
    timeout = cfg["request_timeout_seconds"]
    if state.get("clear") or (active and not target):
        await remove_webhook(bot, api, cfg, "stopped", active)
    elif target != active:
        try:
            registered = await bot.set_webhook(
                url=target, secret_token=state["secret"], drop_pending_updates=False,
                allowed_updates=["message", "callback_query"], request_timeout=timeout,
            )
        except TelegramAPIError:
            registered = False
        action = "registered" if registered else "registration_failed"
        await report(api, "webhook-state", {"action": action, "url": target}, cfg["retry_seconds"])
        if not registered and not active:
            # Keep reading by polling when Telegram confirms the registration never took effect.
            return not (await bot.get_webhook_info(request_timeout=timeout)).url
    else:
        remote = await observe_webhook(bot, api, active, timeout)
        if remote != active:
            action = "fallback" if state["fallback"] and not remote else "registration_lost"
            await report(api, "webhook-state", {"action": action, "url": active}, cfg["retry_seconds"])
        elif state["fallback"]:
            refreshed = (await api.settings())["webhook"]
            if refreshed["fallback"] and refreshed["active"] == active:
                await remove_webhook(bot, api, cfg, "fallback", active)
    await asyncio.sleep(cfg["poll_seconds"])
    return False


async def receive(bot, api, *, retry_seconds):
    offset = None
    while True:
        try:
            cfg = await api.settings()
            state = cfg.get("webhook", {})
            if (state.get("target") or state.get("active") or state.get("clear")) and not await webhook_cycle(bot, api, cfg):
                offset = None
                continue
            poll_seconds = cfg["poll_seconds"]
            updates = await bot.get_updates(
                offset=offset,
                timeout=poll_seconds,
                request_timeout=poll_seconds + cfg["request_timeout_seconds"],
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
        name = cmd["method"]
        method = METHODS[name](**cmd["args"])
        try:
            result = await bot(method, request_timeout=request_timeout)
        except TelegramBadRequest as error:
            detail = error.message.casefold()
            if ((name == "deleteMessage" and "message to delete not found" in detail)
                    or (name == "editMessageText" and "message is not modified" in detail)):
                result = True
            elif name == "editMessageText" and "message to edit not found" in detail:
                receipt["outcome"] = "message_gone"
                result = None
            elif name == "sendPhoto" and cmd.get("card_photo") in ("full", "preview"):
                if not any(reason in detail for reason in PHOTO_LOAD_ERRORS):
                    raise
                receipt["outcome"] = "photo_unavailable"
                result = None
            elif name == "sendPhoto":
                # Commands already queued before the upgrade have no separate text fallback.
                args = cmd["args"]
                fallback = SendMessage(chat_id=args["chat_id"], text=args["caption"],
                                       reply_markup=args.get("reply_markup"))
                result = await bot(fallback, request_timeout=request_timeout)
            else:
                raise
        message_id = getattr(result, "message_id", None)
        if isinstance(message_id, int):
            receipt["message_id"] = message_id
    except (ClientDecodeError, TelegramNetworkError, TelegramServerError, TimeoutError):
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


async def register_commands(bot, timeout):
    scope = BotCommandScopeAllPrivateChats()
    for language, start, cases in ((None, "▶️ Старт", "📋 Мои обращения"), ("en", "▶️ Start", "📋 My requests")):
        try:
            await bot.set_my_commands([BotCommand(command="start", description=start),
                                       BotCommand(command="cases", description=cases)],
                                      scope=scope, language_code=language, request_timeout=timeout)
        except (ClientDecodeError, TelegramAPIError):
            log.warning("Telegram command menu unavailable")


async def run():
    bootstrap = load()
    base_url = bootstrap.api_url + "/internal/"
    headers = {"Authorization": "Bearer " + bootstrap.service_token}
    async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=bootstrap.timeout) as client:
        api = API(client)
        while True:
            try:
                cfg = await api.settings()
                break
            except (httpx.HTTPError, ValueError):
                log.warning("Transport settings unavailable")
                await asyncio.sleep(bootstrap.retry)
        if cfg["delivery_concurrency"] < 1:
            raise SystemExit("delivery_concurrency must be positive")
        server = TelegramAPIServer.from_base(cfg["telegram_url"].rstrip("/"))
        session = AiohttpSession(api=server, timeout=cfg["request_timeout_seconds"])
        async with Bot(bootstrap.bot_token, session=session) as bot, asyncio.TaskGroup() as tasks:
            tasks.create_task(register_commands(bot, cfg["request_timeout_seconds"]))
            tasks.create_task(receive(bot, api, retry_seconds=cfg["retry_seconds"]))
            for _ in range(cfg["delivery_concurrency"]):
                tasks.create_task(deliver(bot, api, cfg))
