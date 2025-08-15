# services/api/app/main.py
import os
import re
import hmac
import json
import hashlib
import logging
from logging.config import dictConfig
from typing import Optional, List, Tuple
from urllib.parse import parse_qsl, unquote_plus
from datetime import datetime

from fastapi import FastAPI, Depends, HTTPException, Request, Query, UploadFile, File, Form
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, delete, func
from sqlalchemy.sql import exists
import aiohttp

from app.db import SessionLocal
from app.models.user import User, Role
from app.models.department import Department
from app.models.report import Report

def setup_json_logging() -> None:
    dictConfig(
        {
            "version": 1,
            "formatters": {
                "json": {
                    "()": "pythonjsonlogger.jsonlogger.JsonFormatter",
                    "fmt": "%(asctime)s %(levelname)s %(name)s %(message)s",
                }
            },
            "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "json"}},
            "root": {"level": "INFO", "handlers": ["console"]},
            "disable_existing_loggers": False,
        }
    )

setup_json_logging()
logger = logging.getLogger("api")

app = FastAPI(title="Atlant API")

async def get_session() -> AsyncSession:
    async with SessionLocal() as session:
        yield session

@app.get("/health")
@app.get("/api/health")
async def health():
    return {"status": "ok"}

ALLOW_BOOTSTRAP_FULL_ADMIN = os.getenv("ALLOW_BOOTSTRAP_FULL_ADMIN", "true").lower() == "true"

def normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    return digits

def compose_fio_from_init_user(user_obj: dict) -> str:
    try:
        first = (user_obj.get("first_name") or "").strip()
        last = (user_obj.get("last_name") or "").strip()
        fio = " ".join(p for p in (first, last) if p).strip()
        if not fio:
            username = user_obj.get("username")
        if username:
            fio = f"@{username}"
        return fio or "—"
    except Exception:
        return "—"

def _parse_admins(raw: str) -> set[int]:
    out: set[int] = set()
    for part in re.split(r"[,\s;]+", raw or ""):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out

MASTER_ADMINS: set[int] = _parse_admins(os.getenv("SUPER_ADMIN_IDS", ""))

async def require_full_admin(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> int:
    admin_id = request.headers.get("X-Admin-Id")
    if not admin_id:
        raise HTTPException(status_code=403, detail="Missing admin header")
    try:
        admin_id_int = int(admin_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Bad admin header")

    # 1) Мастер‑ключ: всегда пропускаем
    if admin_id_int in MASTER_ADMINS:
        return admin_id_int

    # 2) Bootstrap: если full_admin в базе ещё нет — пропускаем
    total_full = await session.scalar(
        select(func.count()).select_from(User).where(User.role == Role.full_admin)
    )
    if total_full == 0 and ALLOW_BOOTSTRAP_FULL_ADMIN:
        return admin_id_int

    # 3) Обычная проверка: пользователь с такой tg_id и ролью full_admin существует?
    user = await session.scalar(
        select(User).where(User.telegram_id == admin_id_int, User.role == Role.full_admin)
    )
    if not user:
        raise HTTPException(status_code=403, detail="Not a full admin")
    return admin_id_int

def tg_verify_webapp_initdata(init_data: str, bot_token: str) -> Tuple[bool, Optional[int]]:
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        hash_recv = pairs.pop("hash", None)
        if not hash_recv:
            return False, None

        data_check_string = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs)).encode()
        secret_key = hmac.new("WebAppData".encode(), bot_token.encode(), hashlib.sha256).digest()
        hash_calc = hmac.new(secret_key, data_check_string, hashlib.sha256).hexdigest()

        if not hmac.compare_digest(hash_calc, hash_recv):
            return False, None

        user_json = pairs.get("user")
        if not user_json:
            return False, None
        user_data = json.loads(unquote_plus(user_json))
        tg_id = int(user_data["id"])
        return True, tg_id
    except Exception as e:
        logger.error(f"verify init_data failed: {e}")
        return False, None

# ===== Схемы =====
class UserCheck(BaseModel):
    telegram_id: int
    phone_number: str

class DepartmentOut(BaseModel):
    id: int
    slug: str
    name: str
    tg_channel_id: Optional[int] = None

class AdminUserCreate(BaseModel):
    phone_number: str
    department_slug: str
    role: str = "user"

class DepartmentCreate(BaseModel):
    slug: str
    name: str
    tg_channel_id: Optional[int] = None

class ReportCreate(BaseModel):
    user_id: int
    department_id: int
    type: str
    payload: dict
    source_message_id: Optional[int] = None

class RoleByPhonePatch(BaseModel):
    phone_number: str
    role: str

class UserOut(BaseModel):
    id: int
    telegram_id: Optional[int]
    phone_number: str
    role: str
    department_id: Optional[int]
    department_slug: Optional[str]

class ReminderUser(BaseModel):
    user_id: int
    telegram_id: int
    role: str

# ===== Departments =====
@app.get("/api/departments")
async def list_departments(session: AsyncSession = Depends(get_session)):
    res = await session.execute(select(Department))
    items = res.scalars().all()
    return [
        DepartmentOut(id=d.id, slug=d.slug, name=d.name, tg_channel_id=d.tg_channel_id).model_dump()
        for d in items
    ]

@app.get("/api/departments/{slug}")
async def get_department(slug: str, session: AsyncSession = Depends(get_session)):
    d = await session.scalar(select(Department).where(Department.slug == slug))
    if not d:
        raise HTTPException(status_code=404, detail="Department not found")
    return DepartmentOut(id=d.id, slug=d.slug, name=d.name, tg_channel_id=d.tg_channel_id).model_dump()

# Создать департамент
@app.post("/api/admin/departments")
async def admin_create_department(
    data: DepartmentCreate,
    session: AsyncSession = Depends(get_session),
    admin_id: int = Depends(require_full_admin),
):
    slug = data.slug.strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{2,32}", slug):
        raise HTTPException(status_code=400, detail="Bad slug")
    exists_dep = await session.scalar(select(Department).where(Department.slug == slug))
    if exists_dep:
        exists_dep.name = data.name
        if data.tg_channel_id is not None:
            exists_dep.tg_channel_id = data.tg_channel_id
        await session.commit()
        return {"ok": True, "id": exists_dep.id, "slug": exists_dep.slug}

    dep = Department(slug=slug, name=data.name, tg_channel_id=data.tg_channel_id)
    session.add(dep)
    await session.commit()
    return {"ok": True, "id": dep.id, "slug": dep.slug}

# Привязать канал к департаменту (рабочий маршрут)
class SetChannelIn(BaseModel):
    slug: str
    tg_channel_id: int

@app.post("/api/admin/departments/set_channel")
async def set_department_channel(
    payload: SetChannelIn,
    session: AsyncSession = Depends(get_session),
    admin_id: int = Depends(require_full_admin),
):
    result = await session.execute(select(Department).where(Department.slug == payload.slug))
    dept = result.scalar_one_or_none()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    dept.tg_channel_id = payload.tg_channel_id
    await session.commit()
    return {"ok": True, "slug": dept.slug, "tg_channel_id": dept.tg_channel_id}

# ===== Users =====
@app.post("/api/users/check")
async def check_user(payload: UserCheck, session: AsyncSession = Depends(get_session)):
    phone = normalize_phone(payload.phone_number)
    res = await session.execute(
        select(User, Department)
        .join(Department, User.department_id == Department.id, isouter=True)
        .where(User.phone_number == phone)
    )
    row = res.first()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")

    user, dept = row[0], row[1]

    if user.telegram_id != payload.telegram_id:
        await session.execute(
            update(User)
            .where(User.telegram_id == payload.telegram_id, User.id != user.id)
            .values(telegram_id=None)
        )
        await session.execute(
            update(User).where(User.id == user.id).values(telegram_id=payload.telegram_id)
        )
        await session.commit()

    return {
        "ok": True,
        "user_id": user.id,
        "role": user.role.value,
        "department_id": getattr(dept, "id", None),
        "department_slug": getattr(dept, "slug", None),
        "tg_channel_id": getattr(dept, "tg_channel_id", None),
    }

@app.get("/api/users/by_telegram/{telegram_id}")
async def get_user_by_telegram(telegram_id: int, session: AsyncSession = Depends(get_session)):
    res = await session.execute(
        select(User, Department)
        .join(Department, User.department_id == Department.id, isouter=True)
        .where(User.telegram_id == telegram_id)
    )
    row = res.first()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    user, dept = row[0], row[1]
    return {
        "ok": True,
        "user_id": user.id,
        "role": user.role.value,
        "department_id": getattr(dept, "id", None),
        "department_slug": getattr(dept, "slug", None),
        "tg_channel_id": getattr(dept, "tg_channel_id", None),
    }

@app.get("/api/admin/users/{user_id}")
async def admin_get_user(
    user_id: int,
    session: AsyncSession = Depends(get_session),
    admin_id: int = Depends(require_full_admin),
):
    res = await session.execute(
        select(User, Department)
        .join(Department, User.department_id == Department.id, isouter=True)
        .where(User.id == user_id)
    )
    row = res.first()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    user, dept = row[0], row[1]
    return {
        "id": user.id,
        "telegram_id": user.telegram_id,
        "phone_number": user.phone_number,
        "role": user.role.value,
        "department_id": getattr(dept, "id", None),
        "department_slug": getattr(dept, "slug", None),
    }

@app.get("/api/admin/users")
async def admin_list_users(
    department_slug: Optional[str] = Query(None),
    session: AsyncSession = Depends(get_session),
    admin_id: int = Depends(require_full_admin),
):
    stmt = select(User, Department).join(Department, User.department_id == Department.id, isouter=True)
    if department_slug:
        stmt = stmt.where(Department.slug == department_slug)
    res = await session.execute(stmt)
    rows = res.all()
    items: List[UserOut] = []
    for row in rows:
        u, d = row[0], row[1]
        items.append(
            UserOut(
                id=u.id,
                telegram_id=u.telegram_id,
                phone_number=u.phone_number,
                role=u.role.value,
                department_id=getattr(d, "id", None),
                department_slug=getattr(d, "slug", None),
            )
        )
    return [i.model_dump() for i in items]

@app.post("/api/admin/users")
async def admin_add_user(
    data: AdminUserCreate,
    session: AsyncSession = Depends(get_session),
    admin_id: int = Depends(require_full_admin),
):
    phone = normalize_phone(data.phone_number)
    dept = await session.scalar(select(Department).where(Department.slug == data.department_slug))
    if not dept:
        raise HTTPException(status_code=400, detail="Unknown department")

    user = await session.scalar(select(User).where(User.phone_number == phone))
    try:
        role = Role(data.role)
    except ValueError:
        raise HTTPException(status_code=400, detail="Bad role")

    if not user:
        user = User(phone_number=phone, department_id=dept.id, role=role)
        session.add(user)
        await session.commit()
        return {"ok": True, "id": user.id}

    user.department_id = dept.id
    user.role = role
    await session.commit()
    return {"ok": True, "id": user.id}

@app.delete("/api/admin/users/by_phone")
async def admin_delete_user_by_phone(
    phone: str = Query(...),
    session: AsyncSession = Depends(get_session),
    admin_id: int = Depends(require_full_admin),
):
    norm = normalize_phone(phone)
    user = await session.scalar(select(User).where(User.phone_number == norm))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    tg_id = user.telegram_id
    uid = user.id
    await session.execute(delete(User).where(User.id == uid))
    await session.commit()
    return {"ok": True, "deleted_id": uid, "telegram_id": tg_id}

@app.patch("/api/admin/users/role_by_phone")
async def admin_set_role_by_phone(
    patch: RoleByPhonePatch,
    session: AsyncSession = Depends(get_session),
    admin_id: int = Depends(require_full_admin),
):
    phone = normalize_phone(patch.phone_number)
    try:
        role = Role(patch.role)
    except ValueError:
        raise HTTPException(status_code=400, detail="Bad role")
    user = await session.scalar(select(User).where(User.phone_number == phone))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.role = role
    await session.commit()
    return {"ok": True, "id": user.id, "role": user.role.value}

# ===== Reports =====
@app.post("/api/reports")
async def create_report(data: ReportCreate, session: AsyncSession = Depends(get_session)):
    r = Report(
        user_id=data.user_id,
        department_id=data.department_id,
        type=data.type,
        payload=data.payload,
        source_message_id=data.source_message_id,
    )
    session.add(r)
    await session.commit()
    return {"ok": True, "id": r.id}

# ===== Reminders =====
@app.get("/api/admin/reminders/pending/{slug}")
async def reminder_pending(
    slug: str,
    since: str = Query(..., description="ISO, e.g. 2025-08-13T00:00:00"),
    session: AsyncSession = Depends(get_session),
    admin_id: int = Depends(require_full_admin),
):
    dept = await session.scalar(select(Department).where(Department.slug == slug))
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")

    try:
        since_dt = datetime.fromisoformat(since)
    except Exception:
        raise HTTPException(status_code=400, detail="Bad 'since' format")

    subq = (
        select(Report.id)
        .where(Report.user_id == User.id, Report.created_at >= since_dt)
        .limit(1)
    )
    stmt = (
        select(User)
        .where(
            User.department_id == dept.id,
            User.role == Role.user,
            User.telegram_id.is_not(None),
            ~exists(subq),
        )
    )
    res = await session.execute(stmt)
    users = res.scalars().all()

    items = [
        {"user_id": u.id, "telegram_id": u.telegram_id, "role": u.role.value}
        for u in users
    ]
    return {"ok": True, "department_slug": slug, "since": since, "count": len(items), "users": items}

# ===== WebApp =====
@app.post("/api/webapp/report")
async def webapp_report(
    init_data: str = Form(...),
    report_type: str = Form(...),  # "z" | "file" | "text"
    text: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    session: AsyncSession = Depends(get_session),
):
    bot_token = os.getenv("BOT_TOKEN")
    if not bot_token:
        raise HTTPException(status_code=500, detail="Bot token not configured")

    ok, tg_id = tg_verify_webapp_initdata(init_data, bot_token)
    if not ok or not tg_id:
        raise HTTPException(status_code=403, detail="Bad init data")

    fio = "—"
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        user_json = pairs.get("user")
        if user_json:
            user_init = json.loads(unquote_plus(user_json))
            fio = compose_fio_from_init_user(user_init)
    except Exception:
        pass

    res = await session.execute(
        select(User, Department)
        .join(Department, User.department_id == Department.id, isouter=True)
        .where(User.telegram_id == tg_id)
    )
    row = res.first()
    if not row:
        raise HTTPException(status_code=403, detail="User not allowed")
    user, dept = row[0], row[1]
    channel_id = getattr(dept, "tg_channel_id", None)
    if not channel_id:
        raise HTTPException(status_code=400, detail="Department channel is not configured")

    caption = (
        "WebApp отчёт.\n"
        f"UserID: {user.id}\n"
        f"ФИО: {fio}\n"
        f"Время: {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')}"
    )
    
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
        if report_type == "text":
            if not text or not text.strip():
                raise HTTPException(status_code=400, detail="Empty text")
            payload = {
                "chat_id": str(channel_id),
                "text": f"{caption}\n\n{text.strip()}",
                "protect_content": "true",
            }
            async with http.post(f"https://api.telegram.org/bot{bot_token}/sendMessage", data=payload) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    logger.error(f"sendMessage failed: {resp.status} {body}")
                    raise HTTPException(status_code=502, detail="Telegram send failed")
            session.add(Report(
                user_id=user.id, department_id=getattr(dept, "id", None),
                type="web_text", payload={"text": text.strip()}, source_message_id=None,
            ))
            await session.commit()
            return {"ok": True}

        if not file:
            raise HTTPException(status_code=400, detail="File is required")
        content = await file.read()
        filename = file.filename or "file"
        mime = file.content_type or "application/octet-stream"

        form = aiohttp.FormData()
        form.add_field("chat_id", str(channel_id))
        form.add_field("caption", caption)
        form.add_field("protect_content", "true")

        is_image = mime.startswith("image/")
        if report_type == "z" and is_image:
            form.add_field("photo", content, filename=filename, content_type=mime)
            tg_url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
            tg_type = "web_z_photo"
        else:
            form.add_field("document", content, filename=filename, content_type=mime)
            tg_url = f"https://api.telegram.org/bot{bot_token}/sendDocument"
            tg_type = "web_file"

        async with http.post(tg_url, data=form) as resp:
            if resp.status != 200:
                body = await resp.text()
                logger.error(f"send media failed: {resp.status} {body}")
                raise HTTPException(status_code=502, detail="Telegram send failed")

        session.add(Report(
            user_id=user.id, department_id=getattr(dept, "id", None),
            type=tg_type, payload={"file_name": filename, "mime": mime, "size": len(content)},
            source_message_id=None,
        ))
        await session.commit()
        return {"ok": True}
