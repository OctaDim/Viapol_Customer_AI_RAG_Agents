"""Check this bot's own API role and Telegram receiver without sending a message."""
import asyncio

import httpx
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import AiogramError

from .settings import load
from .transport import API


async def check():
    bootstrap = load()
    async with httpx.AsyncClient(base_url=bootstrap.api_url + "/internal/",
                                 headers={"Authorization": "Bearer " + bootstrap.service_token},
                                 timeout=bootstrap.timeout) as client:
        cfg = await API(client).settings()
    endpoint = TelegramAPIServer.from_base(cfg["telegram_url"].rstrip("/"))
    async with Bot(bootstrap.bot_token, session=AiohttpSession(api=endpoint, timeout=bootstrap.timeout)) as bot:
        identity = await bot.get_me()
        webhook = await bot.get_webhook_info()
    receiver = cfg["webhook"]
    if webhook.url != receiver["target"] or receiver["target"] != receiver["active"]:
        raise ValueError("Telegram has not confirmed the configured receiver")
    if getattr(identity, "has_topics_enabled", False) is not True:
        raise ValueError("Private topics are disabled for the staff bot")
    print(identity.id)


if __name__ == "__main__":
    try:
        asyncio.run(check())
    except (httpx.HTTPError, AiogramError, ValueError, KeyError):
        raise SystemExit("Проверка роли API или подключения Telegram не пройдена") from None
