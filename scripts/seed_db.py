"""幂等初始化数据库并导入【模拟】业务数据。

用法：python scripts/seed_db.py [--database-url URL]
重复执行不会产生重复记录：每条数据先按主键查询，已存在则跳过（不覆盖已有行）。
"""

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.database import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
    session_scope,
)
from app.models import AgentRun, Device, Document, Store, Ticket, User  # noqa: E402
from scripts import seed_data  # noqa: E402

# 按外键依赖顺序：父表在前
_PLAN = [
    (Store, seed_data.STORES),
    (User, seed_data.USERS),
    (Device, seed_data.DEVICES),
    (Document, seed_data.DOCUMENTS),
    (Ticket, seed_data.TICKETS),
]
ALL_MODELS = [Store, User, Device, Document, Ticket, AgentRun]


def seed_database(session: Session) -> dict[str, int]:
    """向 session 写入模拟数据（不 commit），返回各表本次新插入的行数。"""
    inserted: dict[str, int] = {}
    for model, rows in _PLAN:
        count = 0
        for row in rows:
            if session.get(model, row["id"]) is None:
                session.add(model(**row))
                count += 1
        session.flush()  # 先落库父表，保证外键顺序
        inserted[model.__tablename__] = count
    return inserted


def count_rows(session: Session) -> dict[str, int]:
    return {
        m.__tablename__: session.scalar(select(func.count()).select_from(m)) or 0
        for m in ALL_MODELS
    }


def _missing_doc_files() -> list[str]:
    return [d["file_path"] for d in seed_data.DOCUMENTS if not (PROJECT_ROOT / d["file_path"]).is_file()]


def main() -> int:
    parser = argparse.ArgumentParser(description="初始化数据库并导入模拟数据")
    parser.add_argument("--database-url", default=None, help="默认读取 DATABASE_URL / .env")
    args = parser.parse_args()

    missing = _missing_doc_files()
    if missing:
        print(f"[警告] 以下模拟文档文件不存在：{missing}")

    engine = create_db_engine(args.database_url)
    init_db(engine)
    with session_scope(create_session_factory(engine)) as session:
        inserted = seed_database(session)
    with session_scope(create_session_factory(engine)) as session:
        totals = count_rows(session)

    print(f"数据库：{engine.url.render_as_string(hide_password=True)}")
    print("本次新插入：", inserted)
    print("当前各表总行数：", totals)
    engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
