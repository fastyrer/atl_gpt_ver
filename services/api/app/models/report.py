# services/api/app/models/report.py
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import Integer, BigInteger, DateTime, func, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB
from app.db import Base

class Report(Base):
    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)  # BigInt как в users.id
    department_id: Mapped[int] = mapped_column(Integer, ForeignKey("departments.id", ondelete="CASCADE"), nullable=False)
    type: Mapped[str] = mapped_column(String(20), nullable=False)  # "z_photo" | "file_report" | "food_request" ...
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    source_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=False), server_default=func.now(), nullable=False)