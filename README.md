# IntelliOps

面向企业连锁门店设备巡检与异常处置的可靠性增强 Agent 系统。
当前进度：**Week 1 Day 3** —— 项目骨架、SQLAlchemy 2.x 数据库、模拟数据与数据库测试。
（规划文档见 `docs/PROJECT_SPEC.md`、`docs/CODE_AUDIT.md`，由旧仓库只读复制而来。）

> 仓库内所有门店/用户/设备/工单/维修文档均为**模拟数据**，不连接任何真实企业系统。

## 快速开始

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows
pip install -e ".[dev]"           # 如需 MySQL：pip install -e ".[dev,mysql]"
copy .env.example .env            # 按需修改；.env 已被 git 忽略

python scripts/seed_db.py         # 建表 + 导入模拟数据（可重复执行，幂等）
python -m pytest -v               # 运行数据库测试（使用临时 SQLite，不碰开发库）
```

## 目录

```
app/core/          config.py（配置）、database.py（Engine/Session）、security.py（UserContext 与门店隔离）
app/models/        6 张表的 ORM 模型
app/repositories/  只负责读写数据库，不做权限判断
app/services/      业务只读查询，在此强制门店隔离
data/docs/         模拟设备维修 SOP
scripts/           seed_db.py（幂等初始化）、seed_data.py（模拟数据定义）
tests/             test_database.py
docs/DB_ER.md      ER 图与 SQLite/MySQL 差异
```

调用链：`Service（权限）-> Repository（SQL）-> Session -> 数据库表`。

## 配置要点

`.env.example` 中 `DATABASE_URL`、`LLM_*`、`EMBEDDING_*` 完全独立，Embedding **不会**回退到 LLM 配置。
