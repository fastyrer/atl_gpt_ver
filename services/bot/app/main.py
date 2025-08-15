# services/bot/app/main.py
import asyncio
import logging
import re
import time
import json
from logging.config import dictConfig
from typing import Set, Optional, Any, Tuple, List
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo
from contextlib import suppress

import aiohttp
from pydantic_settings import BaseSettings, SettingsConfigDict
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, CallbackQuery,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove, WebAppInfo,
)
from aiogram.client.default import DefaultBotProperties
import redis.asyncio as aioredis
from aiogram.fsm.storage.redis import RedisStorage, DefaultKeyBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import MenuButtonWebApp
from aiohttp import web
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application


# ---------- Логирование ----------
def setup_json_logging():
    dictConfig({
        "version": 1,
        "formatters": {"json": {"()": "pythonjsonlogger.jsonlogger.JsonFormatter",
                                "fmt": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
        "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "json"}},
        "root": {"level": "INFO", "handlers": ["console"]},
        "disable_existing_loggers": False,
    })

setup_json_logging()
logger = logging.getLogger("bot")


# ---------- Настройки ----------
class Settings(BaseSettings):
    APP_ENV: str = "dev"
    DOMAIN: str = "localhost"

    BOT_TOKEN: str
    BOT_MODE: str = "polling"  # polling | webhook
    WEBHOOK_URL: str = ""
    WEBHOOK_SECRET: str = ""

    WEBAPP_URL: str = "http://localhost/"

    REDIS_URL: str = "redis://redis:6379/0"
    API_BASE: str = "http://api:8000"

    SUPER_ADMIN_IDS: str = ""
    DEFAULT_REPORTS_CHANNEL_ID: str = ""

    RATE_LIMIT_PER_MINUTE: int = 30

    # Напоминания
    REMINDERS_ENABLED: bool = True
    REMINDER_TIMES: str = "18:00"
    REMINDER_TZ: str = "Europe/Moscow"
    SCHEDULER_ADMIN_ID: Optional[int] = None

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()


def parse_admins(s: str) -> Set[int]:
    return {int(x.strip()) for x in s.split(",") if x.strip().isdigit()}

SUPER_ADMINS: Set[int] = parse_admins(settings.SUPER_ADMIN_IDS)
FALLBACK_CHANNEL: Optional[int] = int(settings.DEFAULT_REPORTS_CHANNEL_ID) if settings.DEFAULT_REPORTS_CHANNEL_ID else None

bot = Bot(token=settings.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))


def _is_https_webapp() -> bool:
    url = (settings.WEBAPP_URL or "").strip().lower()
    return url.startswith("https://")


# ---------- FSM ----------
class ReportStates(StatesGroup):
    waiting_for_z_report = State()
    waiting_for_file_report = State()
    waiting_for_food_request = State()


class AdminStates(StatesGroup):
    choosing_action = State()
    add_choose_dept = State()
    add_enter_phone = State()
    del_enter_phone = State()
    set_channel_choose_dept = State()
    set_channel_enter_id = State()
    set_role_enter_phone = State()
    set_role_choose_role = State()
    add_dept_enter_slug = State()
    add_dept_enter_name = State()
    add_dept_enter_channel = State()
    test_channel_choose_dept = State()


# ---------- Утилиты и права ----------
def normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    return digits


def limit_text(text: str, max_len: int = 1800) -> str:
    if not text:
        return ""
    if len(text) <= max_len:
        return text
    return text[:max_len - 3] + "..."


def fmt_ts(dt: datetime, tzname: str = settings.REMINDER_TZ) -> str:
    try:
        tz = ZoneInfo(tzname)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _compose_fio_from_tg_user(u) -> str:
    try:
        first = (getattr(u, "first_name", None) or "").strip()
        last = (getattr(u, "last_name", None) or "").strip()
        fio = " ".join([p for p in (first, last) if p]).strip()
        if not fio:
            username = getattr(u, "username", None)
            if username:
                fio = f"@{username}"
        return fio or "—"
    except Exception:
        return "—"


def _resolve_fio(message: "Message", data: dict) -> str:
    fio = (data or {}).get("full_name")
    if fio and fio.strip():
        return fio.strip()
    return _compose_fio_from_tg_user(message.from_user)


def role_is_full(role: Optional[str], user_id: int) -> bool:
    return role == "full_admin" or user_id in SUPER_ADMINS


def role_is_viewer(role: Optional[str]) -> bool:
    return role == "viewer_admin"


async def safe_json(resp: aiohttp.ClientResponse) -> Any:
    try:
        return await resp.json()
    except Exception:
        return await resp.text()


async def api_get(session: aiohttp.ClientSession, path: str, admin_id: Optional[int] = None) -> Tuple[int, Any]:
    headers = {"X-Admin-Id": str(admin_id)} if admin_id else None
    async with session.get(f"{settings.API_BASE}{path}", headers=headers) as resp:
        return resp.status, await safe_json(resp)


async def api_post(session: aiohttp.ClientSession, path: str, json_: dict, admin_id: Optional[int] = None) -> Tuple[int, Any]:
    headers = {"X-Admin-Id": str(admin_id)} if admin_id else None
    async with session.post(f"{settings.API_BASE}{path}", json=json_, headers=headers) as resp:
        return resp.status, await safe_json(resp)


async def api_patch(session: aiohttp.ClientSession, path: str, json_: dict, admin_id: Optional[int] = None) -> Tuple[int, Any]:
    headers = {"X-Admin-Id": str(admin_id)} if admin_id else None
    async with session.patch(f"{settings.API_BASE}{path}", json=json_, headers=headers) as resp:
        return resp.status, await safe_json(resp)


async def api_delete(session: aiohttp.ClientSession, path: str, admin_id: Optional[int] = None) -> Tuple[int, Any]:
    headers = {"X-Admin-Id": str(admin_id)} if admin_id else None
    async with session.delete(f"{settings.API_BASE}{path}", headers=headers) as resp:
        return resp.status, await safe_json(resp)


# ---------- Профиль пользователя ----------
async def ensure_user_profile(state: FSMContext, telegram_id: int) -> bool:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            status, resp = await api_get(session, f"/api/users/by_telegram/{telegram_id}")
            if status == 200 and isinstance(resp, dict):
                await state.update_data(
                    user_id=resp.get("user_id"),
                    role=resp.get("role"),
                    department_id=resp.get("department_id"),
                    department_slug=resp.get("department_slug"),
                    dept_channel_id=resp.get("tg_channel_id"),
                )
                return True
            else:
                await state.clear()
                return False
    except Exception as e:
        logger.error(f"ensure_user_profile failed: {e}")
        await state.clear()
        return False


# ---------- Определить канал департамента ----------
async def resolve_department_channel(state: FSMContext) -> Optional[int]:
    data = await state.get_data()
    ch = data.get("dept_channel_id")
    if ch:
        return ch
    slug = data.get("department_slug")
    if slug:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                status, d = await api_get(session, f"/api/departments/{slug}")
                if status == 200 and isinstance(d, dict) and d.get("tg_channel_id"):
                    await state.update_data(dept_channel_id=d["tg_channel_id"])
                    return d["tg_channel_id"]
        except Exception as e:
            logger.error(f"resolve_department_channel failed: {e}")
    return FALLBACK_CHANNEL


# ---------- Автоудаление и трекинг сообщений ----------
REDIS_ZSET_KEY = "msg_cleanup_v1"
CHAT_MSGS_PREFIX = "chatmsgs:"
CHAT_MSGS_TTL = 60 * 60 * 49


async def record_message(redis: aioredis.Redis, chat_id: int, message_id: int):
    key = f"{CHAT_MSGS_PREFIX}{chat_id}"
    await redis.rpush(key, message_id)
    await redis.ltrim(key, -1000, -1)
    await redis.expire(key, CHAT_MSGS_TTL)


async def schedule_delete(redis: aioredis.Redis, chat_id: int, message_id: int, after_sec: int = 86400):
    await record_message(redis, chat_id, message_id)
    due = int(time.time()) + after_sec
    payload = json.dumps({"c": chat_id, "m": message_id})
    await redis.zadd(REDIS_ZSET_KEY, {payload: due})


async def cleanup_worker(bot: Bot, redis: aioredis.Redis):
    while True:
        try:
            now = int(time.time())
            items = await redis.zrangebyscore(REDIS_ZSET_KEY, min=0, max=now, start=0, num=100)
            if items:
                for raw in items:
                    try:
                        payload = json.loads(raw)
                        await bot.delete_message(payload["c"], payload["m"])
                    except Exception:
                        pass
                await redis.zrem(REDIS_ZSET_KEY, *items)
        except Exception as e:
            logger.warning(f"cleanup_worker tick failed: {e}")
        await asyncio.sleep(5)


async def cleanup_chat_history(redis: aioredis.Redis, tg_user_id: Optional[int]):
    if not tg_user_id:
        return
    key = f"{CHAT_MSGS_PREFIX}{tg_user_id}"
    ids = await redis.lrange(key, 0, -1)
    if not ids:
        return
    for mid in ids:
        with suppress(Exception):
            await bot.delete_message(tg_user_id, int(mid))
    await redis.delete(key)


# ---------- Антиспам ----------
class RateLimitMiddleware(BaseMiddleware):
    def __init__(self, redis: aioredis.Redis, per_minute: int = 30):
        super().__init__()
        self.redis = redis
        self.per_minute = per_minute

    async def __call__(self, handler, event, data):
        from_user = getattr(event, "from_user", None)
        chat = getattr(event, "chat", None) or getattr(getattr(event, "message", None), "chat", None)
        if not from_user or not chat:
            return await handler(event, data)

        role = None
        if "state" in data:
            with suppress(Exception):
                role = (await data["state"].get_data()).get("role")
        if role_is_full(role, from_user.id):
            return await handler(event, data)

        user_id = from_user.id
        key = f"rl:{user_id}:1m"
        try:
            cur = await self.redis.incr(key)
            if cur == 1:
                await self.redis.expire(key, 60)
            if cur > self.per_minute:
                if isinstance(event, Message):
                    m = await event.answer("Слишком часто. Попробуйте через минуту.")
                    await schedule_delete(self.redis, m.chat.id, m.message_id)
                elif isinstance(event, CallbackQuery):
                    await event.answer("Слишком часто. Попробуйте через минуту.", show_alert=True)
                return
        except Exception:
            pass

        return await handler(event, data)


# ---------- Auto-ACK ----------
class AutoAckCallbackMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if isinstance(event, CallbackQuery):
            try:
                return await handler(event, data)
            finally:
                with suppress(Exception):
                    await event.answer()
        return await handler(event, data)


# ---------- Напоминания ----------
def _parse_times(csv: str) -> List[dtime]:
    out: List[dtime] = []
    for part in csv.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            hh, mm = part.split(":")
            out.append(dtime(int(hh), int(mm)))
        except Exception:
            logger.warning(f"Bad REMINDER_TIMES item: {part}")
    return out


def _today_midnight_iso(tz: ZoneInfo) -> str:
    now = datetime.now(tz)
    start = datetime(now.year, now.month, now.day, 0, 0, 0, tzinfo=tz)
    return start.replace(tzinfo=None).isoformat()


async def _notify_pending_for_department(session: aiohttp.ClientSession, admin_id: int, slug: str) -> int:
    tz = ZoneInfo(settings.REMINDER_TZ)
    since_iso = _today_midnight_iso(tz)
    status, resp = await api_get(session, f"/api/admin/reminders/pending/{slug}?since={since_iso}", admin_id=admin_id)
    if status != 200 or not isinstance(resp, dict) or not resp.get("ok"):
        logger.warning(f"reminders: pending failed for {slug}: {status} {resp}")
        return 0
    users = resp.get("users", [])
    sent = 0
    for u in users:
        tg_id = u.get("telegram_id")
        if not tg_id:
            continue
        try:
            if _is_https_webapp():
                inline = InlineKeyboardBuilder()
                inline.button(text="Открыть форму (WebApp)", web_app=WebAppInfo(url=settings.WEBAPP_URL))
                inline.button(text="Открыть в браузере", url=settings.WEBAPP_URL)
                inline.adjust(1)
                await bot.send_message(
                    tg_id,
                    "Напоминание: пожалуйста, отправьте отчёт за сегодня. Откройте форму:",
                    reply_markup=inline.as_markup(),
                )
            else:
                await bot.send_message(
                    tg_id,
                    "Напоминание: пожалуйста, отправьте отчёт за сегодня.\n"
                    f"Ссылка на форму: {settings.WEBAPP_URL}"
                )
            sent += 1
            await asyncio.sleep(0.03)
        except (TelegramForbiddenError, TelegramBadRequest):
            pass
        except Exception as e:
            logger.error(f"reminders: send failed to {tg_id}: {e}")
    return sent


async def run_reminders_cycle():
    admin_id = settings.SCHEDULER_ADMIN_ID or (next(iter(SUPER_ADMINS)) if SUPER_ADMINS else None)
    if not admin_id:
        logger.warning("reminders: no SCHEDULER_ADMIN_ID or SUPER_ADMIN_IDS set; skip")
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            status, depts = await api_get(session, "/api/departments", admin_id=admin_id)
            if status != 200 or not isinstance(depts, list):
                logger.warning(f"reminders: cannot get departments: {status} {depts}")
                return
            total = 0
            for d in depts:
                slug = d.get("slug")
                if not slug:
                    continue
                sent = await _notify_pending_for_department(session, admin_id, d.get("slug"))
                total += sent
            logger.info(f"reminders: sent total {total} notifications")
    except Exception as e:
        logger.error(f"reminders: cycle failed: {e}")


def _seconds_until(next_dt: datetime) -> float:
    now = datetime.now(ZoneInfo(settings.REMINDER_TZ))
    return max(0.0, (next_dt - now).total_seconds())


def _next_run(tz: ZoneInfo, times: List[dtime]) -> datetime:
    now = datetime.now(tz)
    candidates = []
    for t in times:
        dt = datetime(now.year, now.month, now.day, t.hour, t.minute, 0, tzinfo=tz)
        if dt <= now:
            dt = dt + timedelta(days=1)
        candidates.append(dt)
    return min(candidates) if candidates else now + timedelta(days=1)


async def reminders_worker():
    if not settings.REMINDERS_ENABLED:
        logger.info("reminders: disabled")
        return
    tz = ZoneInfo(settings.REMINDER_TZ)
    times = _parse_times(settings.REMINDER_TIMES)
    if not times:
        logger.warning("reminders: no valid REMINDER_TIMES; disable")
        return
    logger.info(f"reminders: schedule at {', '.join([t.strftime('%H:%M') for t in times])} TZ={settings.REMINDER_TZ}")
    while True:
        next_dt = _next_run(tz, times)
        await asyncio.sleep(_seconds_until(next_dt))
        await run_reminders_cycle()


# ---------- Вспомогательное: сообщение с ссылкой/кнопками на форму ----------
async def send_web_entry(message: Message):
    if _is_https_webapp():
        inline = InlineKeyboardBuilder()
        inline.button(text="Открыть форму (WebApp)", web_app=WebAppInfo(url=settings.WEBAPP_URL))
        inline.button(text="Открыть в браузере", url=settings.WEBAPP_URL)
        inline.adjust(1)
        await message.answer("Откройте форму отчёта:", reply_markup=inline.as_markup())
        return
    await message.answer(
        "Ссылка на форму для браузера (dev):\n"
        f"{settings.WEBAPP_URL}\n\n"
        "Подсказка: чтобы открыть форму внутри Telegram, укажи HTTPS в .env."
    )


# ---------- Админ-панель: хелперы меню (вне create_dispatcher) ----------
def _admin_menu_kb(role: str) -> ReplyKeyboardMarkup:
    if role == "viewer_admin":
        buttons = [
            [KeyboardButton(text="Обновить")],
            [KeyboardButton(text="Выйти из админки")],
        ]
    else:
        buttons = [
            [KeyboardButton(text="+ Добавить сотрудника")],
            [KeyboardButton(text="— Удалить сотрудника")],
            [KeyboardButton(text="🛡 Назначить роль")],
            [KeyboardButton(text="🔗 Привязать канал департамента")],
            [KeyboardButton(text="🛰 Проверить канал департамента")],
            [KeyboardButton(text="📋 Добавить департамент")],
            [KeyboardButton(text="Обновить")],
            [KeyboardButton(text="Выйти из админки")],
        ]
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


async def open_admin_menu(message: Message, state: FSMContext):
    user_id = message.from_user.id
    if user_id in SUPER_ADMINS:
        role = "full_admin"
    else:
        ok = await ensure_user_profile(state, user_id)
        if not ok:
            await message.answer("У вас нет доступа к админ-панели.")
            return
        data = await state.get_data()
        role = data.get("role")
        if not (role_is_full(role, user_id) or role_is_viewer(role)):
            await message.answer("У вас нет доступа к админ-панели.")
            return
    await state.set_state(AdminStates.choosing_action)
    await message.answer(
        f"Админ-панель ({'Полные права' if role == 'full_admin' else 'Наблюдатель'})",
        reply_markup=_admin_menu_kb(role)
    )


# ---------- Dispatcher ----------
async def create_dispatcher() -> Dispatcher:
    redis = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    storage = RedisStorage(redis=redis, key_builder=DefaultKeyBuilder(with_bot_id=True))
    dp = Dispatcher(storage=storage)

    async def startup_tasks():
        asyncio.create_task(cleanup_worker(bot, redis))
        asyncio.create_task(reminders_worker())
        try:
            if _is_https_webapp():
                await bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(
                        text="Открыть форму",
                        web_app=WebAppInfo(url=settings.WEBAPP_URL),
                    )
                )
            else:
                logger.info("Chat menu button skipped: WEBAPP_URL is not HTTPS")
        except Exception as e:
            logger.warning(f"set_chat_menu_button failed: {e}")

    dp.startup.register(startup_tasks)

    # middlewares
    dp.callback_query.middleware(AutoAckCallbackMiddleware())
    dp.message.middleware(RateLimitMiddleware(redis, per_minute=settings.RATE_LIMIT_PER_MINUTE))
    dp.callback_query.middleware(RateLimitMiddleware(redis, per_minute=settings.RATE_LIMIT_PER_MINUTE))

    # ===== Пользовательский флоу =====
    @dp.message(CommandStart())
    async def start(message: Message, state: FSMContext):
        await state.set_state(None)
        if await ensure_user_profile(state, message.from_user.id):
            data = await state.get_data()
            role = data.get("role")
            m = await message.answer("👋 Добро пожаловать обратно!")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            await show_main_menu(message, role=role, user_id=message.from_user.id)
            return

        keyboard = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="📱 Поделиться контактом", request_contact=True)]],
            resize_keyboard=True,
        )
        m = await message.answer("👋 Добро пожаловать! Поделитесь своим контактом.", reply_markup=keyboard)
        await schedule_delete(redis, message.chat.id, message.message_id)
        await schedule_delete(redis, m.chat.id, m.message_id)

    # Открываем админ-меню напрямую
    @dp.message(lambda m: (m.text or "").strip().lower() in {"админ панель", "/admin", "admin", "/админ"})
    async def admin_entry_fallback(message: Message, state: FSMContext):
        await open_admin_menu(message, state)

    # --- Админ-панель: рабочие обработчики (state: AdminStates.choosing_action) ---

    def _norm(t: Optional[str]) -> str:
        return (t or "").strip().lower()

    async def _require_full_admin(message: Message, state: FSMContext) -> bool:
        ok = await ensure_user_profile(state, message.from_user.id)
        if not ok:
            await message.answer("Нужно подтвердить доступ. Нажмите /start.")
            return False
        role = (await state.get_data()).get("role")
        if not role_is_full(role, message.from_user.id):
            await message.answer("Недостаточно прав.")
            return False
        return True

    async def _get_departments(admin_id: int) -> list:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                status, depts = await api_get(session, "/api/departments", admin_id=admin_id)
                if status == 200 and isinstance(depts, list):
                    return depts
        except Exception as e:
            logger.error(f"_get_departments failed: {e}")
        return []

    def _dept_kb(depts: list, prefix: str):
        kb = InlineKeyboardBuilder()
        for d in depts:
            slug = d.get("slug")
            name = d.get("name") or slug
            if slug:
                kb.button(text=name, callback_data=f"{prefix}:{slug}")
        kb.adjust(2)
        kb.button(text="Отмена", callback_data=f"{prefix}:__cancel__")
        return kb.as_markup()

    # Выход/обновить
    @dp.message(AdminStates.choosing_action, F.text.func(lambda t: _norm(t) == "выйти из админки"))
    async def admin_exit(message: Message, state: FSMContext):
        await state.clear()
        ok = await ensure_user_profile(state, message.from_user.id)
        role = (await state.get_data()).get("role") if ok else None
        await show_main_menu(message, role=role, user_id=message.from_user.id)

    @dp.message(AdminStates.choosing_action, F.text.func(lambda t: _norm(t) == "обновить"))
    async def admin_refresh(message: Message, state: FSMContext):
        await open_admin_menu(message, state)

    # 1) Добавить сотрудника
    @dp.message(AdminStates.choosing_action, F.text.func(lambda t: _norm(t) in {"+ добавить сотрудника", "добавить сотрудника"}))
    async def add_user_start(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return
        admin_id = message.from_user.id
        depts = await _get_departments(admin_id)
        if not depts:
            await message.answer("Нет доступных департаментов. Сначала создайте департамент.")
            return
        await state.set_state(AdminStates.add_choose_dept)
        await message.answer("Выберите департамент для нового сотрудника:", reply_markup=_dept_kb(depts, "adm_add_user_dept"))

    @dp.callback_query(F.data.startswith("adm_add_user_dept:"))
    async def add_user_choose_dept(cb: CallbackQuery, state: FSMContext):
        slug = cb.data.split(":", 1)[1]
        if slug == "__cancel__":
            await open_admin_menu(cb.message, state)
            return
        await state.update_data(add_user_dept_slug=slug)
        await state.set_state(AdminStates.add_enter_phone)
        await cb.message.answer(f"Департамент: {slug}\nВведите телефон сотрудника (в любом формате).")

    @dp.message(AdminStates.add_enter_phone, F.text)
    async def add_user_enter_phone(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return
        phone = normalize_phone(message.text)
        data = await state.get_data()
        slug = data.get("add_user_dept_slug")
        if not slug:
            await message.answer("Сначала выберите департамент.")
            await open_admin_menu(message, state)
            return
        payload = {"phone_number": phone, "department_slug": slug}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                status, resp = await api_post(session, "/api/admin/users", payload, admin_id=message.from_user.id)
            if status in (200, 201):
                await message.answer(f"✅ Сотрудник добавлен.\nТелефон: +{phone}\nДепартамент: {slug}")
            elif status == 409:
                await message.answer("Сотрудник с таким телефоном уже существует.")
            else:
                await message.answer(f"❌ Не удалось добавить сотрудника. Код: {status}\n{resp}")
        except Exception as e:
            logger.error(f"add_user_enter_phone failed: {e}")
            await message.answer("Ошибка при добавлении сотрудника.")
        await open_admin_menu(message, state)

    # 2) Удалить сотрудника (+ очистка чата)
    @dp.message(AdminStates.choosing_action, F.text.func(lambda t: _norm(t) in {"— удалить сотрудника", "- удалить сотрудника", "удалить сотрудника"}))
    async def del_user_start(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return
        await state.set_state(AdminStates.del_enter_phone)
        await message.answer("Введите телефон сотрудника, которого нужно удалить:")

    @dp.message(AdminStates.del_enter_phone, F.text)
    async def del_user_enter_phone(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return
        phone = normalize_phone(message.text)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                # удалить по телефону
                status, resp = await api_delete(session, f"/api/admin/users/by_phone?phone={phone}", admin_id=message.from_user.id)
            if status in (200, 204):
                await message.answer("✅ Пользователь удалён.")
                try:
                    tg_id = None
                    if isinstance(resp, dict):
                        tg_id = resp.get("telegram_id")
                    if tg_id:
                        await cleanup_chat_history(redis, tg_id)
                except Exception:
                    pass
            else:
                await message.answer(f"❌ Не удалось удалить пользователя. Код: {status}\n{resp}")
        except Exception as e:
            logger.error(f"del_user_enter_phone failed: {e}")
            await message.answer("Ошибка при удалении пользователя.")
        await open_admin_menu(message, state)

    # 3) Назначить роль (по телефону)
    @dp.message(AdminStates.choosing_action, F.text.func(lambda t: _norm(t) in {"🛡 назначить роль", "назначить роль"}))
    async def set_role_start(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return
        await state.set_state(AdminStates.set_role_enter_phone)
        await message.answer("Введите телефон сотрудника, которому назначаем роль:")

    @dp.message(AdminStates.set_role_enter_phone, F.text)
    async def set_role_enter_phone(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return
        phone = normalize_phone(message.text)
        await state.update_data(target_phone=phone)
        kb = InlineKeyboardBuilder()
        kb.button(text="Полные права (full_admin)", callback_data="adm_role:full_admin")
        kb.button(text="Наблюдатель (viewer_admin)", callback_data="adm_role:viewer_admin")
        kb.button(text="Обычный (user)", callback_data="adm_role:user")
        kb.adjust(1)
        await message.answer(f"Телефон: +{phone}\nВыберите роль:", reply_markup=kb.as_markup())

    @dp.callback_query(F.data.startswith("adm_role:"))
    async def set_role_apply(cb: CallbackQuery, state: FSMContext):
        role = cb.data.split(":", 1)[1]
        data = await state.get_data()
        phone = data.get("target_phone")
        if not phone:
            await cb.message.answer("Не найден телефон. Начните заново.")
            await open_admin_menu(cb.message, state)
            return
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                status, resp = await api_patch(
                    session,
                    "/api/admin/users/role_by_phone",
                    {"phone_number": phone, "role": role},
                    admin_id=cb.from_user.id
                )
            if status in (200, 204):
                await cb.message.answer(f"✅ Роль обновлена: {role}")
            else:
                await cb.message.answer(f"❌ Не удалось обновить роль. Код: {status}\n{resp}")
        except Exception as e:
            logger.error(f"set_role_apply failed: {e}")
            await cb.message.answer("Ошибка при назначении роли.")
        await open_admin_menu(cb.message, state)

    # 4) Привязать канал департамента (POST set_channel)
    @dp.message(AdminStates.choosing_action, F.text.func(lambda t: _norm(t) in {"🔗 привязать канал департамента", "привязать канал департамента"}))
    async def set_channel_start(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return
        admin_id = message.from_user.id
        depts = await _get_departments(admin_id)
        if not depts:
            await message.answer("Нет департаментов.")
            return
        await state.set_state(AdminStates.set_channel_choose_dept)
        await message.answer("Выберите департамент:", reply_markup=_dept_kb(depts, "adm_set_channel_dept"))

    @dp.callback_query(F.data.startswith("adm_set_channel_dept:"))
    async def set_channel_choose_dept(cb: CallbackQuery, state: FSMContext):
        slug = cb.data.split(":", 1)[1]
        if slug == "__cancel__":
            await open_admin_menu(cb.message, state)
            return
        await state.update_data(set_channel_dept_slug=slug)
        await state.set_state(AdminStates.set_channel_enter_id)
        await cb.message.answer(f"Департамент: {slug}\nВведите ID канала (например -1001234567890).")

    @dp.message(AdminStates.set_channel_enter_id, F.text)
    async def set_channel_enter_id(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return

        def _parse_channel_id_local(txt: str) -> Optional[int]:
            t = (txt or "").strip().lower()
            if t in {"0", "нет", "none", "no", "-"}:
                return None
            m = re.match(r"-?\d+", t or "")
            return int(m.group(0)) if m else None

        ch_id = _parse_channel_id_local(message.text)
        data = await state.get_data()
        slug = data.get("set_channel_dept_slug")
        if not slug or ch_id is None:
            await message.answer("Некорректный ID канала или не выбран департамент.")
            await open_admin_menu(message, state)
            return

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                status, resp = await api_post(
                    session,
                    "/api/admin/departments/set_channel",
                    {"slug": slug, "tg_channel_id": ch_id},
                    admin_id=message.from_user.id
                )

            if status in (200, 204):
                await message.answer("✅ Канал привязан. Пробую отправить тестовое сообщение...")
                try:
                    await bot.send_message(ch_id, f"Тест: канал привязан к департаменту {slug}.")
                    await message.answer("Сообщение доставлено — всё ок.")
                except Exception as e:
                    await message.answer(f"Не удалось отправить в канал. Проверьте, что бот админ. Ошибка: {e}")
            else:
                await message.answer(f"❌ Не удалось привязать канал. Код: {status}\n{resp}")
        except Exception as e:
            logger.error(f"set_channel_enter_id failed: {e}")
            await message.answer("Ошибка при привязке канала.")
        await open_admin_menu(message, state)

    # 5) Проверить канал департамента
    @dp.message(AdminStates.choosing_action, F.text.func(lambda t: _norm(t) in {"🛰 проверить канал департамента", "проверить канал департамента"}))
    async def test_channel_start(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return
        admin_id = message.from_user.id
        depts = await _get_departments(admin_id)
        if not depts:
            await message.answer("Нет департаментов.")
            return
        await state.set_state(AdminStates.test_channel_choose_dept)
        await message.answer("Выберите департамент:", reply_markup=_dept_kb(depts, "adm_test_channel_dept"))

    @dp.callback_query(F.data.startswith("adm_test_channel_dept:"))
    async def test_channel_choose_dept(cb: CallbackQuery, state: FSMContext):
        slug = cb.data.split(":", 1)[1]
        if slug == "__cancel__":
            await open_admin_menu(cb.message, state)
            return
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                status, d = await api_get(session, f"/api/departments/{slug}", admin_id=cb.from_user.id)
            if status == 200 and isinstance(d, dict) and d.get("tg_channel_id"):
                ch_id = d["tg_channel_id"]
                try:
                    await bot.send_message(ch_id, f"Тест: проверка канала департамента {slug}.")
                    await cb.message.answer("✅ Сообщение доставлено — бот может писать в канал.")
                except Exception as e:
                    await cb.message.answer(f"❌ Не удалось отправить в канал. Проверьте права бота. Ошибка: {e}")
            else:
                await cb.message.answer("У департамента не настроен канал.")
        except Exception as e:
            logger.error(f"test_channel_choose_dept failed: {e}")
            await cb.message.answer("Ошибка при проверке канала.")
        await open_admin_menu(cb.message, state)

    # 6) Добавить департамент
    @dp.message(AdminStates.choosing_action, F.text.func(lambda t: _norm(t) in {"📋 добавить департамент", "добавить департамент"}))
    async def add_dept_start(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return
        await state.set_state(AdminStates.add_dept_enter_slug)
        await message.answer("Введите slug департамента (латиницей, например: sales):")

    @dp.message(AdminStates.add_dept_enter_slug, F.text)
    async def add_dept_enter_slug(message: Message, state: FSMContext):
        slug = _norm(message.text).replace(" ", "-")
        if not re.fullmatch(r"[a-z0-9_-]{2,32}", slug or ""):
            await message.answer("Некорректный slug. Разрешены латинские буквы, цифры, _, -, длина 2–32.")
            return
        await state.update_data(new_dept_slug=slug)
        await state.set_state(AdminStates.add_dept_enter_name)
        await message.answer("Введите название департамента:")

    @dp.message(AdminStates.add_dept_enter_name, F.text)
    async def add_dept_enter_name(message: Message, state: FSMContext):
        name = message.text.strip()
        if not name:
            await message.answer("Название не может быть пустым.")
            return
        await state.update_data(new_dept_name=name)
        await state.set_state(AdminStates.add_dept_enter_channel)
        await message.answer("Введите ID канала (-100...) или 0 если пока нет:")

    @dp.message(AdminStates.add_dept_enter_channel, F.text)
    async def add_dept_enter_channel(message: Message, state: FSMContext):
        if not await _require_full_admin(message, state):
            return
        # ID канала может быть 0 (не привязали)
        t = (message.text or "").strip().lower()
        ch_id = None
        if t not in {"0", "нет", "none", "no", "-"}:
            m = re.match(r"-?\d+", t or "")
            if m:
                ch_id = int(m.group(0))

        data = await state.get_data()
        slug, name = data.get("new_dept_slug"), data.get("new_dept_name")
        payload = {"slug": slug, "name": name}
        if ch_id is not None:
            payload["tg_channel_id"] = ch_id
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                status, resp = await api_post(session, "/api/admin/departments", payload, admin_id=message.from_user.id)
            if status in (200, 201):
                await message.answer(f"✅ Департамент создан: {name} ({slug})")
            else:
                await message.answer(f"❌ Не удалось создать департамент. Код: {status}\n{resp}")
        except Exception as e:
            logger.error(f"add_dept_enter_channel failed: {e}")
            await message.answer("Ошибка при создании департамента.")
        await open_admin_menu(message, state)

    # ===== Служебное: кто я
    @dp.message(Command("whoami"))
    async def whoami(message: Message, state: FSMContext):
        ok = await ensure_user_profile(state, message.from_user.id)
        data = await state.get_data() if ok else {}
        role = data.get("role")
        dept = data.get("department_slug") or data.get("department_id")
        is_full = role_is_full(role, message.from_user.id)
        txt = (
            f"TG_ID: {message.from_user.id}\n"
            f"role: {role}\n"
            f"full_admin: {is_full}\n"
            f"dept: {dept}\n"
        )
        await message.answer(txt)

    @dp.message(F.contact)
    async def handle_contact(message: Message, state: FSMContext):
        contact = message.contact
        if not contact.user_id or contact.user_id != message.from_user.id:
            m = await message.answer("Нужно поделиться своим контактом через кнопку в чате.")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        user_phone_number = normalize_phone(contact.phone_number)
        telegram_id = message.from_user.id

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                status, data = await api_post(session, "/api/users/check",
                                              {"telegram_id": telegram_id, "phone_number": user_phone_number})
                if status == 200:
                    await state.update_data(
                        user_id=data.get("user_id"),
                        role=data.get("role"),
                        department_id=data.get("department_id"),
                        dept_channel_id=data.get("tg_channel_id"),
                        department_slug=data.get("department_slug"),
                    )
                    m1 = await message.answer(
                        f"✅ Спасибо! Ваш номер {contact.phone_number} подтвержден.",
                        reply_markup=ReplyKeyboardRemove(),
                    )
                    await show_main_menu(message, role=data.get("role"), user_id=message.from_user.id)
                    await schedule_delete(redis, message.chat.id, message.message_id)
                    await schedule_delete(redis, m1.chat.id, m1.message_id)
                elif status == 404:
                    m1 = await message.answer("❌ Извините, ваш номер не найден.", reply_markup=ReplyKeyboardRemove())
                    await schedule_delete(redis, message.chat.id, message.message_id)
                    await schedule_delete(redis, m1.chat.id, m1.message_id)
                else:
                    logger.error(f"/check error: {status} {data}")
                    m1 = await message.answer("Произошла ошибка на сервере. Попробуйте позже.")
                    await schedule_delete(redis, message.chat.id, message.message_id)
                    await schedule_delete(redis, m1.chat.id, m1.message_id)
        except aiohttp.ClientConnectorError:
            m1 = await message.answer("Не могу связаться с сервером. Попробуйте позже.")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m1.chat.id, m1.message_id)

    async def show_main_menu(message: Message, role: Optional[str], user_id: int):
        is_admin = role_is_full(role, user_id) or role_is_viewer(role)

        rows = [
            [KeyboardButton(text="Открыть форму (ссылка)")],
        ]
        if _is_https_webapp():
            rows.append([KeyboardButton(text="Открыть форму (Web)", web_app=WebAppInfo(url=settings.WEBAPP_URL))])
        if is_admin:
            rows.append([KeyboardButton(text="Админ панель")])

        keyboard = ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)
        m = await message.answer("Выберите действие:", reply_markup=keyboard)
        await schedule_delete(redis, m.chat.id, m.message_id)
        await send_web_entry(message)

    @dp.message(F.text == "Открыть форму (ссылка)")
    async def open_form_link(message: Message):
        await send_web_entry(message)

    @dp.message(Command("web"))
    async def open_web(message: Message):
        await send_web_entry(message)

    # ----- Хендлеры отчётов оставлены (кнопок в меню нет) -----
    @dp.message(F.text == "Отправить Z-отчет")
    async def ask_z_report(message: Message, state: FSMContext):
        if not await ensure_user_profile(state, message.from_user.id):
            keyboard = ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text="📱 Поделиться контактом", request_contact=True)]],
                resize_keyboard=True,
            )
            m = await message.answer("Нужно подтвердить доступ. Поделитесь контактом.", reply_markup=keyboard)
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return
        await state.set_state(ReportStates.waiting_for_z_report)
        m = await message.answer("Пришлите фото, видео или GIF Z-отчёта (можно документ).")
        await schedule_delete(redis, message.chat.id, message.message_id)
        await schedule_delete(redis, m.chat.id, m.message_id)

    @dp.message(ReportStates.waiting_for_z_report)
    async def handle_z_report_media(message: Message, state: FSMContext):
        if not await ensure_user_profile(state, message.from_user.id):
            m = await message.answer("Не удалось определить пользователя. Нажмите /start.")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        data = await state.get_data()
        user_id = data.get("user_id")
        fio = _resolve_fio(message, data)
        report_type = "z_photo"
        file_id = None
        mime = ""
        caption = limit_text(message.caption or "")
        if message.photo:
            file_id = message.photo[-1].file_id
            mime = "image/jpeg"
            report_type = "z_photo"
        elif message.animation:
            file_id = message.animation.file_id
            mime = "video/mp4"
            report_type = "z_animation"
        elif message.video:
            file_id = message.video.file_id
            mime = "video/mp4"
            report_type = "z_video"
        elif message.document:
            file_id = message.document.file_id
            mime = message.document.mime_type or "application/octet-stream"
            report_type = "z_file"

        if not file_id:
            m = await message.answer("Это не похоже на медиа/файл. Пришлите фото, видео, GIF или документ.")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        await schedule_delete(redis, message.chat.id, message.message_id)

        dept_channel_id = await resolve_department_channel(state)
        if not dept_channel_id:
            m = await message.answer("Канал департамента не настроен. Обратитесь к администратору.")
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        try:
            await bot.copy_message(
                chat_id=dept_channel_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
                caption=f"Отчёт (Z).\nUserID: {user_id}\nФИО: {fio}\nВремя: {fmt_ts(message.date)}\n{caption}",
                protect_content=True,
            )
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            logger.error(f"Failed to send to channel {dept_channel_id}: {e}")
            m = await message.answer("❌ Не удалось отправить отчёт: канал не найден или у бота нет прав.")
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                department_id = data.get("department_id")
                if department_id:
                    await api_post(session, "/api/reports", {
                        "user_id": user_id,
                        "department_id": department_id,
                        "type": report_type,
                        "payload": {"file_id": file_id, "caption": caption, "mime": mime},
                        "source_message_id": message.message_id,
                    })
        except Exception as e:
            logger.error(f"Failed to log report: {e}")

        await state.set_state(None)
        m = await message.answer("✅ Спасибо! Ваш отчёт принят и отправлен.")
        await show_main_menu(message, role=data.get("role"), user_id=message.from_user.id)
        await schedule_delete(redis, m.chat.id, m.message_id)

    @dp.message(F.text == "Отправить файловый отчет")
    async def ask_file_report(message: Message, state: FSMContext):
        if not await ensure_user_profile(state, message.from_user.id):
            keyboard = ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text="📱 Поделиться контактом", request_contact=True)]],
                resize_keyboard=True,
            )
            m = await message.answer("Нужно подтвердить доступ. Поделитесь контактом.", reply_markup=keyboard)
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return
        await state.set_state(ReportStates.waiting_for_file_report)
        m = await message.answer("Пришлите документ (Word, PDF, Excel и т.п.). Можно приложить подпись текстом.")
        await schedule_delete(redis, message.chat.id, message.message_id)
        await schedule_delete(redis, м.chat.id, м.message_id)

    @dp.message(ReportStates.waiting_for_file_report)
    async def handle_file_report(message: Message, state: FSMContext):
        if not await ensure_user_profile(state, message.from_user.id):
            m = await message.answer("Не удалось определить пользователя. Нажмите /start.")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        data = await state.get_data()
        user_id = data.get("user_id")
        fio = _resolve_fio(message, data)
        if not message.document:
            m = await message.answer("Это не документ. Пожалуйста, отправьте файл (DOC, PDF, XLS и т.п.).")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        await schedule_delete(redis, message.chat.id, message.message_id)

        dept_channel_id = await resolve_department_channel(state)
        if not dept_channel_id:
            m = await message.answer("Канал департамента не настроен. Обратитесь к администратору.")
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        caption = limit_text(message.caption or "")
        try:
            await bot.copy_message(
                chat_id=dept_channel_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
                caption=f"Файловый отчёт.\nUserID: {user_id}\nФИО: {fio}\nВремя: {fmt_ts(message.date)}\n{caption}",
                protect_content=True,
            )
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            logger.error(f"Failed to send file report to channel {dept_channel_id}: {e}")
            m = await message.answer("❌ Не удалось отправить отчёт: канал не найден или у бота нет прав.")
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                department_id = data.get("department_id")
                if department_id:
                    await api_post(session, "/api/reports", {
                        "user_id": user_id,
                        "department_id": department_id,
                        "type": "file_report",
                        "payload": {
                            "file_id": message.document.file_id,
                            "file_name": message.document.file_name,
                            "mime": message.document.mime_type or "application/octet-stream",
                            "file_size": message.document.file_size,
                            "caption": caption,
                        },
                        "source_message_id": message.message_id,
                    })
        except Exception as e:
            logger.error(f"Failed to log file report: {e}")

        await state.set_state(None)
        m = await message.answer("✅ Спасибо! Файловый отчёт принят и отправлен.")
        await show_main_menu(message, role=data.get("role"), user_id=message.from_user.id)
        await schedule_delete(redis, m.chat.id, m.message_id)

    @dp.message(F.text == "Заявка на питание")
    async def ask_food_request(message: Message, state: FSMContext):
        if not await ensure_user_profile(state, message.from_user.id):
            keyboard = ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text="📱 Поделиться контактом", request_contact=True)]],
                resize_keyboard=True,
            )
            m = await message.answer("Нужно подтвердить доступ. Поделитесь контактом.", reply_markup=keyboard)
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return
        await state.set_state(ReportStates.waiting_for_food_request)
        m = await message.answer("Опишите заявку на питание текстом.\nНапример: «12.08, обед на 4 персоны в 13:30».")
        await schedule_delete(redis, message.chat.id, message.message_id)
        await schedule_delete(redis, m.chat.id, m.message_id)

    @dp.message(ReportStates.waiting_for_food_request, F.text)
    async def handle_food_request(message: Message, state: FSMContext):
        if not await ensure_user_profile(state, message.from_user.id):
            m = await message.answer("Не удалось определить пользователя. Нажмите /start.")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        data = await state.get_data()
        user_id = data.get("user_id")
        fio = _resolve_fio(message, data)
        await schedule_delete(redis, message.chat.id, message.message_id)

        dept_channel_id = await resolve_department_channel(state)
        if not dept_channel_id:
            m = await message.answer("Канал департамента не настроен. Обратитесь к администратору.")
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        text = message.text.strip()
        if not text:
            m = await message.answer("Пустое сообщение. Опишите заявку текстом.")
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        try:
            await bot.send_message(
                chat_id=dept_channel_id,
                text=f"Заявка на питание.\nUserID: {user_id}\nФИО: {fio}\nВремя: {fmt_ts(message.date)}\n\n{limit_text(text)}",
                protect_content=True,
            )
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            logger.error(f"Failed to send food request to channel {dept_channel_id}: {e}")
            m = await message.answer("❌ Не удалось отправить заявку: канал не найден или у бота нет прав.")
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                department_id = data.get("department_id")
                if department_id:
                    await api_post(session, "/api/reports", {
                        "user_id": user_id,
                        "department_id": department_id,
                        "type": "food_request",
                        "payload": {"text": text},
                        "source_message_id": message.message_id,
                    })
        except Exception as e:
            logger.error(f"Failed to log food request: {e}")

        await state.set_state(None)
        m = await message.answer("✅ Заявка на питание отправлена.")
        await show_main_menu(message, role=(await state.get_data()).get("role"), user_id=message.from_user.id)
        await schedule_delete(redis, m.chat.id, m.message_id)

    # ===== /msg =====
    @dp.message(Command("msg"))
    async def admin_msg(message: Message, state: FSMContext):
        if not await ensure_user_profile(state, message.from_user.id):
            m = await message.answer("Нужно подтвердить доступ. Нажмите /start.")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return
        role = (await state.get_data()).get("role")
        if not role_is_full(role, message.from_user.id):
            m = await message.answer("Недостаточно прав.")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, m.chat.id, m.message_id)
            return

        parts = message.text.split(maxsplit=2)
        if len(parts) < 3:
            m = await message.answer("Использование: /msg 123 Текст сообщения")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, м.chat.id, м.message_id)
            return

        try:
            internal_user_id = int(parts[1])
        except ValueError:
            m = await message.answer("UserID должен быть числом. Пример: /msg 123 Привет")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, м.chat.id, м.message_id)
            return

        text = parts[2].strip()
        if not text:
            m = await message.answer("Пустой текст. Пример: /msg 123 Привет")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, м.chat.id, м.message_id)
            return

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                status, resp = await api_get(session, f"/api/admin/users/{internal_user_id}", admin_id=message.from_user.id)
                if status != 200 or not isinstance(resp, dict) or not resp.get("telegram_id"):
                    m = await message.answer("Не удалось найти пользователя или его telegram_id.")
                    await schedule_delete(redis, message.chat.id, message.message_id)
                    await schedule_delete(redis, м.chat.id, м.message_id)
                    return
                tg_id = resp["telegram_id"]
                await bot.send_message(tg_id, limit_text(text))
                m = await message.answer("✅ Сообщение отправлено.")
                await schedule_delete(redis, message.chat.id, message.message_id)
                await schedule_delete(redis, м.chat.id, м.message_id)
        except Exception as e:
            logger.error(f"/msg failed: {e}")
            m = await message.answer("Ошибка отправки.")
            await schedule_delete(redis, message.chat.id, message.message_id)
            await schedule_delete(redis, м.chat.id, м.message_id)

    return dp


# ---------- Запуск ----------
async def run_polling():
    dp = await create_dispatcher()
    logger.info("Starting bot in polling mode...")
    await dp.start_polling(bot, skip_updates=True)


async def run_webhook():
    dp = await create_dispatcher()
    app = web.Application()

    async def health(_):
        return web.json_response({"status": "ok"})
    app.router.add_get("/health", health)

    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path="/telegram/webhook")
    setup_application(app, dp, bot=bot)

    await bot.set_webhook(
        url=f"{settings.WEBHOOK_URL}/telegram/webhook",
        secret_token=settings.WEBHOOK_SECRET,
        drop_pending_updates=True,
    )

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", 8081)
    await site.start()
    logger.info("Webhook server started on :8081")
    while True:
        await asyncio.sleep(3600)


def main():
    mode = settings.BOT_MODE.lower()
    if mode == "webhook":
        asyncio.run(run_webhook())
    else:
        asyncio.run(run_polling())


if __name__ == "__main__":
    main()