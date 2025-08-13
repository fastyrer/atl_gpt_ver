# services/api/app/models/user.py
from enum import Enum as PyEnum

from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import String, BigInteger, Integer, DateTime, func, ForeignKey
from sqlalchemy import Enum as SqlEnum  # SQLA Enum
from app.db import Base

class Role(str, PyEnum):
    user = "user"
    viewer_admin = "viewer_admin"
    full_admin = "full_admin"

class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # выровнено с init-миграцией
    phone_number: Mapped[str] = mapped_column(String(20), unique=True, index=True, nullable=False)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, index=True, nullable=True)

    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id"), nullable=True)
    role: Mapped[Role] = mapped_column(SqlEnum(Role, name="role"), default=Role.user, nullable=False)

    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=False), server_default=func.now(), nullable=False)
    updated_at: Mapped[DateTime] = mapped_column(DateTime(timezone=False), server_default=func.now(), onupdate=func.now(), nullable=False)