"""ORM 基类与公共工具。"""

from datetime import datetime, timezone

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# 显式约束命名规则：SQLite / MySQL 下约束名一致，也便于后续迁移工具识别。
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def utcnow() -> datetime:
    """naive UTC 时间（SQLite 不保存时区，统一约定为 UTC）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)
