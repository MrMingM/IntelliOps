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
import sqlite3
from collections import defaultdict

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.models.base import Base


def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    """SQLite 默认不校验外键，必须每个新连接都执行 PRAGMA。"""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")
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


ACTIVE_TICKET_INDEX = "uq_tickets_active_device_issue"


def is_active_ticket_unique_violation(exc: IntegrityError) -> bool:
    """只识别本业务唯一约束；其他完整性错误按原异常处理。"""
    original = exc.orig
    if isinstance(original, sqlite3.IntegrityError):
        return (
            getattr(original, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE
            and str(original).strip() == "UNIQUE constraint failed: tickets.device_id, tickets.issue_type"
        )
    # psycopg 3 / psycopg2：必须同时匹配 SQLSTATE 和约束名。
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return (
        sqlstate == "23505"
        and getattr(getattr(original, "diag", None), "constraint_name", None) == ACTIVE_TICKET_INDEX
    )


def is_idempotency_pk_violation(exc: IntegrityError) -> bool:
    """只识别幂等记录主键；不把业务唯一键、外键等错误混为一谈。"""
    original = exc.orig
    if isinstance(original, sqlite3.IntegrityError):
        return (
            getattr(original, "sqlite_errorcode", None) in (
                sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY, sqlite3.SQLITE_CONSTRAINT_UNIQUE,
            )
            and str(original).strip() == "UNIQUE constraint failed: idempotency_records.operation_id"
        )
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return (
        sqlstate == "23505"
        and getattr(getattr(original, "diag", None), "constraint_name", None) == "pk_idempotency_records"
    )


def ensure_active_ticket_unique_index(engine: Engine) -> None:
    """SQLite 存量库检查与迁移。持写锁检查并建索引，不自动改动任何业务数据。"""
    if engine.dialect.name != "sqlite":
        raise NotImplementedError("存量索引迁移目前仅支持 SQLite")
    ddl = (
        f"CREATE UNIQUE INDEX {ACTIVE_TICKET_INDEX} ON tickets (device_id, issue_type) "
        "WHERE status IN ('OPEN', 'IN_PROGRESS')"
    )
    with engine.connect() as conn:
        # 避免扫描与建索引之间出现另一个写事务；失败时整个迁移回滚。
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            rows = conn.exec_driver_sql(
                "SELECT id, device_id, issue_type FROM tickets "
                "WHERE status IN ('OPEN', 'IN_PROGRESS') ORDER BY device_id, issue_type, id"
            ).all()
            groups = defaultdict(list)
            noncanonical = []
            for ticket_id, device_id, issue_type in rows:
                normalized = issue_type.strip().lower()
                groups[(device_id, normalized)].append(ticket_id)
                if not normalized or issue_type != normalized:
                    noncanonical.append((ticket_id, device_id, issue_type))
            conflicts = {key: ids for key, ids in groups.items() if len(ids) > 1}
            if conflicts or noncanonical:
                raise RuntimeError(
                    f"活跃工单存量数据不满足唯一性/规范化要求："
                    f"重复组合及工单ID={conflicts!r}；非规范记录={noncanonical!r}。"
                    "请人工核对，未删除或修改任何工单。"
                )
            existing = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                (ACTIVE_TICKET_INDEX,),
            ).scalar_one_or_none()
            if existing is None:
                conn.exec_driver_sql(ddl)
            else:
                indexes = conn.exec_driver_sql("PRAGMA index_list('tickets')").mappings().all()
                meta = next((row for row in indexes if row["name"] == ACTIVE_TICKET_INDEX), None)
                columns = [row[2] for row in conn.exec_driver_sql(
                    f"PRAGMA index_info('{ACTIVE_TICKET_INDEX}')"
                )]
                if (
                    meta is None or not meta["unique"] or not meta["partial"]
                    or columns != ["device_id", "issue_type"]
                    or " ".join(existing.split()) != ddl
                ):
                    raise RuntimeError(f"同名索引定义不符合预期：{existing!r}；请人工迁移。")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def init_db(engine: Engine | None = None) -> None:
    """创建全部表（幂等：已存在的表不会重建）。"""
    import app.models  # noqa: F401  确保所有模型已注册到 Base.metadata

    engine = engine or get_engine()
    Base.metadata.create_all(engine)
    if engine.dialect.name == "sqlite":
        ensure_active_ticket_unique_index(engine)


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
