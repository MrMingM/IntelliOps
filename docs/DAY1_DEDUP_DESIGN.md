# Week 2 Day 1 — 业务去重

- 同一全局设备 ID、同一规范化类别（strip/lower）、OPEN/IN_PROGRESS 最多一条；不同类别或结案后可新建。
- 设备权限先于查重。Service 实时复查，数据库部分唯一索引兜底；唯一冲突 rollback 后新事务重新授权并查工单。查不到（例如获胜工单已结案）则 BUSINESS_CONFLICT 无 data；不虚构编号。锁、其他完整性错误等仍为 DB_ERROR。不增加自动重试、不实现请求幂等。
- SQLite 每连接 foreign_keys=ON、busy_timeout=5000。PostgreSQL 声明同样的部分索引，按 SQLSTATE 23505 + constraint_name 分类；真实 PostgreSQL 尚未验证。
- SQLite 已有库：先备份，停止应用写入后调用 init_db(engine) 或 ensure_active_ticket_unique_index(engine)。后者在 BEGIN IMMEDIATE 下检查活跃数据（含规范化后重复、非规范类别），报出冲突 ID 并回滚，绝不删除或自动修改；缺索引则创建，同名错误定义则拒绝。历史数据不受部分索引限制。索引键存储的是规范化字符串，直接绕过 Service 的非规范化写入不在本轮保护范围内。
- MySQL 8.0 不支持 WHERE 部分索引；ORM 不在 MySQL 上生成错误的全表唯一索引。未来可用生成列 active_slot（活跃为 1，结案为 NULL）+ UNIQUE(device_id, issue_type, active_slot)，并验证实际方言迁移、错误码 1062 与具体索引、并发及 NULL 语义；目前 MySQL 不具备本轮数据库兜底保证，不作为 B1 验收后端。
- B0 冻结版本历史记录不动。D4 重放测试原样保留：其两次成功断言与 B1 唯一性冲突，必须在 B0 上运行才能保留原含义；B1 不代表已实现幂等。原 tests/test_eval_baseline.py 的四个重复写入评分器测试也依赖 B0 行为，未在本轮许可范围内修改。全量 B1 测试存在这些历史断言冲突，不能宣称全绿。
- 旧工具成功/commit 失败/示例测试改用不同故障类别；D3 与索引断言切换 B1 预期。冻结检查仅允许本次五个 app 文件发生变化，其余 app 文件和 Prompt 仍受保护。历史日志、Agent、Prompt 不变。
- 离线验收命令：python -m pytest -q -s tests/test_day1_dedup.py；python -m pytest -q。使用无 .env 的隔离测试目录与临时 SQLite；不调用真实 LLM。
