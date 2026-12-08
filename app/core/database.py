"""数据库连接与 Session 生命周期管理（SQLAlchemy 2.x）。

约定：
- 不存在进程级全局 Session；全局只缓存 Engine / sessionmaker（它们线程安全）。
- 每个请求 / 任务通过 session_scope()（或 FastAPI 的 get_session）拿到自己的 Session，
  正常结束 commit，异常 rollback，最终一定 close。
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.models.base import Base


def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    """SQLite 默认不校验外键，必须每个新连接都执行 PRAGMA。"""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def _ensure_sqlite_parent_dir(url: str) -> None:
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite" and parsed.database not in (None, "", ":memory:"):
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)


def create_db_engine(url: str | None = None, echo: bool | None = None) -> Engine:
    settings = get_settings()
    url = url or settings.database_url
    _ensure_sqlite_parent_dir(url)
    kwargs: dict = {"echo": settings.db_echo if echo is None else echo, "pool_pre_ping": True}
    if make_url(url).get_backend_name() == "sqlite":
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(url, **kwargs)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _enable_sqlite_foreign_keys)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@lru_cache
def get_engine() -> Engine:
    return create_db_engine()


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    return create_session_factory(get_engine())


def init_db(engine: Engine | None = None) -> None:
    """创建全部表（幂等：已存在的表不会重建）。"""
    import app.models  # noqa: F401  确保所有模型已注册到 Base.metadata

    Base.metadata.create_all(engine or get_engine())


@contextmanager
def session_scope(
    session_factory: Callable[[], Session] | None = None,
) -> Iterator[Session]:
    """事务边界：成功 commit，任何异常 rollback 后重新抛出，最后 close。"""
    session = (session_factory or get_session_factory())()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def get_session() -> Iterator[Session]:
    """FastAPI 依赖：Depends(get_session)。每个请求一个独立 Session。"""
    with session_scope() as session:
        yield session
