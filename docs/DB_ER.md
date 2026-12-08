# IntelliOps 数据库 ER 图与表结构说明

> 所有业务数据均为 **模拟数据**（见 `scripts/seed_data.py`），不对应任何真实企业。
> ORM 位于 `app/models/`，SQLAlchemy 2.x 声明式风格。

## ER 图

```mermaid
erDiagram
    stores ||--o{ users : "store_id (可空: ops_admin)"
    stores ||--o{ devices : "store_id"
    stores ||--o{ documents : "store_id (可空: 全门店通用)"
    stores ||--o{ tickets : "store_id"
    devices ||--o{ tickets : "device_id"
    users ||--o{ tickets : "reported_by"
    users ||--o{ agent_runs : "user_id"

    stores {
        string id PK "String(32)"
        string name "String(128)"
        string location "String(255) 可空"
    }
    users {
        string id PK "String(32)"
        string username UK "String(64)"
        string role "store_staff | ops_admin"
        string store_id FK "可空"
    }
    devices {
        string id PK "如 camera_001"
        string store_id FK
        string device_type "camera/router/nvr"
        string model "如 CAM-A100"
        string status "online/offline/alarm/maintenance"
    }
    documents {
        string id PK
        string title
        string version
        string device_model "可空=型号通用"
        string store_id FK "可空=全门店通用"
        string allowed_role "all | ops_admin"
        string file_path
    }
    tickets {
        string id PK
        string device_id FK
        string store_id FK "冗余，须等于设备所属门店"
        string reported_by FK
        string issue_type
        text description
        string status "OPEN/IN_PROGRESS/RESOLVED/CLOSED"
        datetime created_at
    }
    agent_runs {
        string id PK "即 task_id"
        string user_id FK
        text user_query
        string task_status
        datetime created_at
        datetime finished_at "可空"
    }
```

> **approvals 表**：第 2–3 周（人工审批阶段）预留，**Day 3 不建表**。

## 设计要点

- **工单状态**：`OPEN`、`IN_PROGRESS` 为"未完成"；`RESOLVED`、`CLOSED` 为"已完成"（常量见 `app/models/ticket.py`）。
- **门店隔离**：`store_staff` 只能访问本门店；`ops_admin`（`store_id` 为空）第一版可访问全部模拟门店。判定在 `app/core/security.py` 的 `ensure_store_access`，由 Service 层调用。
- **文档可见性**：`DocumentRepository.list_accessible` 在 SQL 层过滤——`store_staff` 仅见 `allowed_role='all'` 且（`store_id` 为空或等于本人门店）的文档。
- **tickets.store_id 冗余**：便于按门店在数据库层过滤；写入时必须与 `devices.store_id` 一致（seed 里由设备映射生成，Day 4 创建工单时需在 Service 里校验）。
- **取舍说明**：设备不存在返回 `DeviceNotFound`，设备存在但越权返回 `PermissionDenied`，两者可被用来探测设备编号是否存在；Day 4 如要求完全不泄露，可统一为"设备不存在或无权访问"。
- 所有字符串列显式指定长度；约束均命名（`app/models/base.py` 的 `NAMING_CONVENTION`）。

## SQLite（开发/测试）与 MySQL（目标）差异备忘

| 方面 | SQLite | MySQL (InnoDB) |
| --- | --- | --- |
| 外键 | 默认**不校验**；本项目在 `app/core/database.py` 通过 `connect` 事件对每个连接执行 `PRAGMA foreign_keys=ON` | 默认校验，无需设置 |
| 并发写 | 库级写锁，同一时刻仅一个写事务；并发写易遇 `database is locked` | 行级锁，并发写能力强，需关注死锁与锁等待超时 |
| 事务隔离 | 实质为串行化（读不阻塞写取决于 journal 模式） | 默认 `REPEATABLE READ`，存在间隙锁；"先查后建"的工单去重需配合唯一约束/幂等键（第 3 周） |
| CHECK 约束 | 支持 | 8.0.16 起才真正生效，更低版本被忽略 |
| 类型 | 弱类型，`String(n)` 长度不强制 | `VARCHAR(n)` 强制长度，必须显式指定；中文需 `utf8mb4` |
| 时间 | `DateTime` 以文本存储，无时区 | `DATETIME` 无时区；本项目统一存 naive UTC |
| DDL | `create_all` 即可 | 生产建议改用 Alembic 迁移（本阶段未引入） |
