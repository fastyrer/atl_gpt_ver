import logging
import asyncio
from logging.config import dictConfig
from pydantic_settings import BaseSettings, SettingsConfigDict
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message
from aiogram.client.default import DefaultBotProperties
import redis.asyncio as aioredis
from aiogram.fsm.storage.redis import RedisStorage, DefaultKeyBuilder
from aiohttp import web
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application


# --- Логирование ---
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


# --- Настройки ---
class Settings(BaseSettings):
    APP_ENV: str = "dev"
    DOMAIN: str
    BOT_TOKEN: str
    BOT_MODE: str = "polling"  # polling или webhook
    WEBHOOK_URL: str = ""
    WEBHOOK_SECRET: str = ""
    REDIS_URL: str = "redis://redis:6379/0"
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
setup_json_logging()
logger = logging.getLogger("bot")


# --- Bot и Dispatcher ---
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

    @dp.message(F.text)
    async def whereami(message: Message):
        if message.text.strip().lower() == "/whereami":
            await message.answer(f"chat_id: <code>{message.chat.id}</code>")

    return dp


# --- Webhook режим ---
async def run_webhook():
    logger.info("Creating dispatcher...")
    dp = await create_dispatcher()
    logger.info("Dispatcher created. Setting up webhook server...")

    # Создаем веб-приложение aiohttp
    app = web.Application()
    app["dp"] = dp

    # Добавляем health-check эндпоинт
    async def health(request):
        return web.json_response({"status": "ok"})
    app.router.add_get("/health", health)

    # Регистрируем обработчик вебхуков
    SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=settings.WEBHOOK_SECRET
    ).register(app, path="/webhook")

    # Устанавливаем вебхук в Telegram
    setup_application(app, dp, bot=bot)
    await bot.set_webhook(
        settings.WEBHOOK_URL,
        secret_token=settings.WEBHOOK_SECRET,
        drop_pending_updates=True,
        allowed_updates=dp.resolve_used_update_types(),
    )

    # Запускаем веб-сервер, который будет работать вечно
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", 8081)
    logger.info(f"Webhook listening on 0.0.0.0:8081 -> {settings.WEBHOOK_URL}")
    await site.start()

    # Этот цикл будет держать процесс живым
    while True:
        await asyncio.sleep(3600)


# --- Polling режим ---
async def run_polling():
    logger.info("Creating dispatcher...")
    dp = await create_dispatcher()
    logger.info("Dispatcher created. Starting polling...")
    await dp.start_polling(bot)


# --- Точка входа ---
def main():
    logger.info(f"Starting bot in '{settings.BOT_MODE}' mode.")
    if settings.BOT_MODE == "webhook":
        asyncio.run(run_webhook())
    else:
        asyncio.run(run_polling())

if __name__ == "__main__":
    main()
