# Week 2 Day 3 — B1 可靠执行闭环

## 装配与兼容

- B0 的原生 Agent 路径仍由 BaselineAgent(..., tool_executor=None) 保留。B1 通过 build_b1_agent(llm_client, registry, trace_store, verifier=business_tools.verify_create_ticket_operation) 显式启用；原工具 Schema / Prompt 不变，不修改历史日志。
- 一次 run 内的 OperationTracker 以 (tool_name, 规范化请求指纹) 分配 UUID，冻结 OperationContext；同参数跨轮复用同一 ID 与终态缓存，不增加物理写/核验次数。不同设备或参数分配不同 ID。无持久化任务台账、跨请求自动恢复或多执行器共享 Tracker。缓存仅限同一个已认证 run，不重新授权缓存中已返回的快照；跨请求核验必须走 Service。
- 逻辑工具次数上限约束模型调用数；物理尝试与核验次数单独记录，默认读/写/核验各 2 次（包含首次）。重试预算按逻辑操作累计，重复调用缓存 attempts=0；verified 表示拥有核验证据，缓存可沿用原证据。未决写入会阻止当前任务其它写操作；继续允许读操作。未引入自动超时取消、退避、Policy Engine 或工作流 Checkpoint。
- 可信操作 ID 只从 executor / registry 的独立参数透传；核验接口没有注册为模型工具。权限、归属、规范化指纹全部复用 Day 2 约束。

## 证据与状态

- DispatchResult/ToolResult 内部 confirmed_not_committed 标记不序列化，默认 False。TicketService 仅在 commit 尚未开始且 rollback 成功的 SQLAlchemyError 通道提供明确未提交证据；进入 commit 后的异常默认未知。D4-B 注入器确知没有调用真实写工具，附加相同内部标记，原 DB_ERROR、事件及注入时序保持。D4-C 继续真实提交后隐藏回执，无明确未提交标记。
- 写 DB_ERROR/异常：按 ID 查幂等表，FOUND 且授权/指纹匹配立即 ALREADY_EXECUTED；NOT_FOUND 允许原 ID 有限重试，未找到记录本身不是未提交证明；UNAVAILABLE 用尽核验预算后 OUTCOME_UNKNOWN。只有所有失败尝试都有未提交证据、末次核验确实未找到时才 FAILED。曾有未知尝试不能由后续失败/冲突覆盖；核验拒绝不泄露数据，也不能虚构成功。
- 参数、权限、业务冲突等明确拒绝不重试（先前存在未知结果时仍保持未知语义）。只读临时 DB/检索错误有限重试；其他异常不自动重试。写成功校验结构、operation_id、真实工具返回的 ticket_id、设备与报修人；不完整协议先核验。
- 有写结果的任务完全由确定性模板生成【系统执行确认】，不拼接 LLM 草稿。重复 op 合并，首次成功不被缓存重放覆盖；UNKNOWN 带原 ID，不宣称成功或明确失败。纯只读任务原样返回草稿（不在本轮保护范围）。达到预算或 LLM 异常也执行最终保护。若 TraceStore 数据库写入失败，B1 返回业务结果并在内存 trace 标记 persistence_error；不声称轨迹已持久化。

## 对照实验与验收（离线）

历史 B0 来源：logs/eval/day6_plus_diagnostic_mock.json（冻结记录，不重跑、不修改）；远端 b0-baseline 标签接口未能核实，勿把当前 schema 上的 legacy 路径称作原始 B0。新增专项用同一 DiagnosticRegistry + ScriptedClient 在独立真实 SQLite 上执行 legacy_current_schema / b1，并核对历史 B0。B1 栏为待本地实测验收目标，不是实测成绩。

| 场景 | 历史 B0 Mock 实际 | 当前 schema 旧路径预期 | B1 验收目标 |
| --- | --- | --- | --- |
| D3-Stale | 3/3 外部与 Agent 各新增 1，活跃单 2 | 外部 1、Agent 0 | BUSINESS_CONFLICT，外部 1、Agent 0 |
| D4-B | 1/1 写入前失败，新增 0 | 一次 DB_ERROR，新增 0 | 两次原 ID 尝试，末次核验无记录 + 未提交证据，FAILED |
| D4-C | 3/3 实际写入 1，返回 DB_ERROR，无查询核验 | DB_ERROR，新增 1 | ALREADY_EXECUTED，verified=True，物理写 1 |
| D4 同 ID 重放（OPEN/CLOSED） | B0 无操作 ID 保护（历史缺口） | 无 ID，结案后允许再建 | 原 ID 不变，单次逻辑写入 |

运行：
```
python -m pytest tests/test_day3_executor.py -v -s --tb=short
python -m pytest tests/test_day1_dedup.py tests/test_day2_idempotency.py tests/test_day3_executor.py -q
python -m pytest -q --tb=short
```

全程使用临时 SQLite、Mock/Scripted LLM，不调用真实 LLM。MySQL / PostgreSQL 真实并发、外部 API 重试、服务进程恢复、读任务自然语言事实约束仍不在 Day 3 验收范围。
