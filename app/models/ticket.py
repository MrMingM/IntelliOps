from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, utcnow

TICKET_STATUSES = ("OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED")
ACTIVE_TICKET_STATUSES = ("OPEN", "IN_PROGRESS")  # 未完成
FINISHED_TICKET_STATUSES = ("RESOLVED", "CLOSED")  # 已完成


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        CheckConstraint(
            "status IN ('OPEN', 'IN_PROGRESS', 'RESOLVED', 'CLOSED')",
            name="status_valid",
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("devices.id"), nullable=False, index=True
    )
    # 冗余存放门店，便于按门店做数据库层过滤；写入时必须与 device.store_id 一致
    store_id: Mapped[str] = mapped_column(
        ForeignKey("stores.id"), nullable=False, index=True
    )
    reported_by: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    issue_type: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    device: Mapped["Device"] = relationship()  # noqa: F821
