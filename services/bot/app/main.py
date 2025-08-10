import logging
from logging.config import dictConfig
from aiohttp import web
from pydantic_settings import BaseSettings, SettingsConfigDict

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiogram.client.default import DefaultBotProperties

import redis.asyncio as aioredis
from aiogram.fsm.storage.redis import RedisStorage, DefaultKeyBuilder


# ---------- Логирование ----------
def setup_json_logging():
    dictConfig({
        "version": 1,
        "formatters": {
            "json": {
                "()": "pythonjsonlogger.jsonlogger.JsonFormatter",
                "fmt": "%(asctime)s %(levelname)s %(name)s %(message)s",
            }
        },
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "json",
            }
        },
        "root": {"level": "INFO", "handlers": ["console"]},
        "disable_existing_loggers": False,
    })


# ---------- Настройки ----------
class Settings(BaseSettings):
    APP_ENV: str = "dev"
    BOT_TOKEN: str
    WEBHOOK_URL: str
    WEBHOOK_SECRET: str
    REDIS_URL: str = "redis://redis:6379/0"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
setup_json_logging()
logger = logging.getLogger("bot")


# ---------- Bot и Dispatcher ----------
bot = Bot(
    token=settings.BOT_TOKEN,
    default=DefaultBotProperties(parse_mode="HTML")
)


async def create_dispatcher():
    redis = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    storage = RedisStorage(redis=redis, key_builder=DefaultKeyBuilder(with_bot_id=True))
    dp = Dispatcher(storage=storage)

    @dp.message(CommandStart())
    async def start(message: Message):
        await message.answer("Привет! Я живой. /start работает ✅")

    @dp.channel_post()
    async def on_channel_post(message: Message):
        logger.info("channel_post", extra={
            "chat_id": message.chat.id,
            "title": message.chat.title,
            "text": (message.text or "")[:200]
        })

    @dp.message(F.text)
    async def echo_chat_id(message: Message):
        if message.text.strip().lower() == "/whereami":
            await message.answer(f"chat_id: <code>{message.chat.id}</code>")

    return dp


# ---------- Startup / Shutdown ----------
async def on_startup(app: web.Application):
    dp: Dispatcher = app["dp"]
    await bot.set_webhook(
        settings.WEBHOOK_URL,
        secret_token=settings.WEBHOOK_SECRET,
        drop_pending_updates=True,
        allowed_updates=dp.resolve_used_update_types(),
    )
    logger.info("Webhook set", extra={"url": settings.WEBHOOK_URL})


async def on_shutdown(app: web.Application):
    await bot.delete_webhook(drop_pending_updates=False)
    logger.info("Webhook deleted")


# ---------- Создание приложения ----------
async def app_factory():
    dp = await create_dispatcher()

    web_app = web.Application()
    web_app["dp"] = dp

    web_app.on_startup.append(on_startup)
    web_app.on_shutdown.append(on_shutdown)

    # health check
    async def health(request):
        return web.json_response({"status": "ok"})
    web_app.router.add_get("/health", health)

    # webhook endpoint
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=settings.WEBHOOK_SECRET).register(
        web_app, path="/webhook"
    )
    setup_application(web_app, dp, bot=bot)

    return web_app


# ---------- Точка входа ----------
def main():
    import asyncio
    app = asyncio.run(app_factory())
    web.run_app(app, host="0.0.0.0", port=8081)

if __name__ == "__main__":
    main()
