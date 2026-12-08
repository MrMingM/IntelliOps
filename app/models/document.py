from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Document(Base):
    """维修规范文档元数据（正文在 file_path 指向的文件中）。"""

    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint("allowed_role IN ('all', 'ops_admin')", name="allowed_role_valid"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    # NULL 表示不限定型号的通用规范
    device_model: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # NULL 表示全门店通用
    store_id: Mapped[str | None] = mapped_column(
        ForeignKey("stores.id"), nullable=True, index=True
    )
    allowed_role: Mapped[str] = mapped_column(String(32), nullable=False, default="all")
    file_path: Mapped[str] = mapped_column(String(255), nullable=False)
