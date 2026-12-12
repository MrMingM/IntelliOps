# Week 2 Day 2 — 可信逻辑操作标识与幂等

## 契约

- 可信调用方负责在逻辑写操作开始时分配 operation_id，并在重试时复用。工具 Schema 不包含它；BusinessTools 只接受独立关键字元数据，不自动生成 ID。旧调用无 ID 时仍只有 Day 1 业务防重；Day 3 再接入可靠执行器，工作流恢复留第三周。
- 标识全局唯一，strip 后长度 1–64，大小写敏感（SQLite 默认 BINARY）；同操作类型 + 规范化业务字段的 SHA-256 指纹用于一致性检查，不是身份凭证。先校验当前设备权限，再查记录、核对原用户、最后比对指纹。不同用户连原结果也不可见。
- idempotency_records 只保存成功写操作，主键 operation_id；response_json 存首次 TicketView 快照，工具从该快照重建原结果并增加 replayed / execution_status 元数据。结案后旧 ID 返回旧 OPEN 创建快照，不代表当前状态；新 ID 才是新业务操作。未成功的 ID 不占位；不设置自动过期或删除。旧 Day 1 工单不自动补建幂等记录。

## 事务与竞态

- tickets.add / idempotency.add 均 flush，共用同一 Session，仅一次 commit；任何提交前异常回滚两表。若提交成功但回执丢失，返回 DB_ERROR 不代表必然未提交，调用方带原 ID 重试可恢复快照。
- 预查命中活跃工单或写入撞唯一键，rollback 后重新授权并先重查幂等记录。匹配同一操作则返回 ALREADY_EXECUTED；异用户 PERMISSION_DENIED，异参数 IDEMPOTENCY_CONFLICT。没有匹配记录且为 Day 1 业务冲突才返回 BUSINESS_CONFLICT；其他完整性错误与锁错误仍是 DB_ERROR。只将已识别的活跃唯一键或幂等主键冲突恢复为重放，避免把无关约束失败掩盖成成功。
- 两线程同 ID：可能先撞 tickets 部分唯一索引，也可能撞幂等表主键（例如参数指向不同设备）。落败事务全量回滚。SQLite busy_timeout 沿用 Day 1；锁超时不自动重试。PostgreSQL 主键命名按 Base 的 pk_idempotency_records，分类支持 psycopg/psycopg2 元数据，尚未实库验证。MySQL 业务防重与大小写敏感标识/索引方言仍待适配。
- init_db 自动创建新增表（存量 SQLite 库不改历史记录）。seed_db 的六类种子统计保留；幂等表初始为空。权限/校验/业务冲突不写成功记录。

## 离线验收

python -m pytest -q -s tests/test_day2_idempotency.py
python -m pytest -q

旧 D4 无 ID 重放行为测试保持不变，证明没有可信 ID 的调用不具备操作幂等。冻结测试仅增加 Day 2 已授权原有模型注册文件；Agent、Prompt、Schema 保持不变。专项测试使用独立文件 SQLite、Barrier 并发及真实两表计数，包含双索引竞态、不同用户/参数、事务回滚、重连与回执丢失。
