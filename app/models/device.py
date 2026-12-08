from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base

DEVICE_STATUSES = ("online", "offline", "alarm", "maintenance")


class Device(Base):
    __tablename__ = "devices"
    __table_args__ = (
        CheckConstraint(
            "status IN ('online', 'offline', 'alarm', 'maintenance')",
            name="status_valid",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # 如 camera_001
    store_id: Mapped[str] = mapped_column(
        ForeignKey("stores.id"), nullable=False, index=True
    )
    device_type: Mapped[str] = mapped_column(String(32), nullable=False)  # camera/router/nvr
    model: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)

    store: Mapped["Store"] = relationship(back_populates="devices")  # noqa: F821
