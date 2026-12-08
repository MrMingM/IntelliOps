from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('store_staff', 'ops_admin')", name="role_valid"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    # ops_admin 不绑定具体门店（第一版可访问全部模拟门店），故允许为空
    store_id: Mapped[str | None] = mapped_column(
        ForeignKey("stores.id"), nullable=True, index=True
    )

    store: Mapped["Store | None"] = relationship()  # noqa: F821
