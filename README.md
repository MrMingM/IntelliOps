# IntelliOps

面向企业连锁门店设备巡检与异常处置的可靠性增强 Agent 系统。

**当前进度 · Week 1 已完成。** 原生 Agent、四个业务工具和诊断评测已就绪。智谱真实评测覆盖 8 个场景、14 次隔离运行，初版通过 12/14，修正两处文本误判后用同批数据重算为 14/14。第一周报告记录了暴露的工程问题和第二周受控 Agent 的改进目标。 [第一周诊断评测报告](docs/WEEK1_BASELINE_EVAL.md)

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

## 文档索引

| 文档 | 内容 |
|---|---|
| [第一周 Baseline 诊断评测](docs/WEEK1_BASELINE_EVAL.md) | 14 次真实运行、两套评分、原始轨迹索引和改进依据 |
| [项目规格](docs/PROJECT_SPEC.md) | 业务范围、验收标准和阶段规划 |
| [代码审计](docs/CODE_AUDIT.md) | 旧项目模块复用和迁移分析 |
| [数据库设计](docs/DB_ER.md) | 数据表关系与 SQLite/MySQL 差异 |
| [业务工具](docs/TOOLS.md) | 四个工具的参数与返回结构 |

## 目录

```
app/core/          config.py（配置）、database.py（Engine/Session）、security.py（UserContext 与门店隔离）
app/models/        6 张表的 ORM 模型
app/repositories/  只负责读写数据库，不做权限判断
app/services/      设备与工单业务操作，在此强制门店隔离
app/agent/         原生 Agent 循环、工具注册、模型适配和轨迹保存
app/tools/         设备、工单与维修规范工具
data/docs/         模拟设备维修 SOP
eval/              诊断任务定义、故障注入和判分
scripts/           模拟数据初始化、Agent 演示和诊断评测入口
tests/             数据库、业务工具、Agent 循环和评测判分测试
docs/DB_ER.md      ER 图与 SQLite/MySQL 差异
```

调用链：`Service（权限）-> Repository（SQL）-> Session -> 数据库表`。

## 配置要点

`.env.example` 中 `DATABASE_URL`、`LLM_*`、`EMBEDDING_*` 完全独立，Embedding **不会**回退到 LLM 配置。
