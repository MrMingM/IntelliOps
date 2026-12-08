# IntelliOps 业务工具

四个工具可由后端独立调用。调用方通过 `BusinessTools(session_factory, embedding_provider=...)` 注入数据库会话工厂和可选的文本向量提供方。每次调用通过关键字参数 `user_context` 传入后端认证过的 `UserContext`。模型只填写下表中的业务参数。

## 调用关系

```mermaid
flowchart TD
    I["模型业务参数"] --> A["BusinessTools 参数校验"]
    U["后端认证的 UserContext"] --> A
    A -->|get_device| D["DeviceService"]
    A -->|search_tickets / create_ticket| T["TicketService"]
    A -->|search_knowledge| K["KnowledgeService"]
    T --> D
    K -. 提供设备编号时确认访问权并取型号 .-> D
    D --> DR["DeviceRepository"]
    T --> TR["TicketRepository"]
    DR --> DB[("数据库")]
    TR --> DB
    K --> KR["DocumentRepository 按角色、门店及可选型号筛选"]
    KR --> DB
    KR --> C["只读取授权文档并切分原文"]
    C --> V["FAISS 向量相似度排序"]
    C --> B["BM25 中文关键词排序"]
    V --> R["RRF 按两边的排名合并"]
    B --> R
```

`search_knowledge` 每次先查数据库里的授权文档，再从项目的 `data/docs/` 读取这些文件并建立内存索引。提供 `device_id` 时，设备须可访问，候选范围为该型号和通用文档。Markdown 文档没有物理页码，统一记为第 1 页。`retrieval_score` 是排序合并后的分值。真实向量服务使用 `EMBEDDING_API_KEY`、`EMBEDDING_MODEL` 和可选的 `EMBEDDING_BASE_URL`。

`search_tickets` 按创建时间从新到旧返回，`ACTIVE` 包含 `OPEN` 和 `IN_PROGRESS`。查不到历史时返回空列表。`create_ticket` 从设备档案和可信用户身份取得门店和报告人，提交成功后返回新工单编号。写入或提交出错会回滚。设备已有未完成工单时，仍可创建新工单。

## 入参定义

| 工具 | 必填字段 | 可选字段 |
| --- | --- | --- |
| `search_knowledge` | `query`，1–2000 字符 | `device_id`，1–64 字符或空值。`top_k`，1–10，默认 3 |
| `get_device` | `device_id`，1–64 字符 | |
| `search_tickets` | `device_id`，1–64 字符 | `status`，`OPEN`、`IN_PROGRESS`、`RESOLVED`、`CLOSED`、`ACTIVE` 或空值。`limit`，1–100，默认 10 |
| `create_ticket` | `device_id` 和 `issue_type`，各 1–64 字符。`description`，1–4000 字符 | |

所有字段均拒绝多余键。字符串会去掉两端空白。通过 `get_openai_tool_schemas()` 获取可用作 OpenAI Chat Completions `tools` 参数的函数定义。

<details>
<summary>四个工具实际导出的 JSON 定义</summary>

```json
[
  {
    "type": "function",
    "function": {
      "name": "search_knowledge",
      "description": "查询有权访问的维修规范并返回原文证据。",
      "parameters": {
        "additionalProperties": false,
        "properties": {
          "query": {
            "maxLength": 2000,
            "minLength": 1,
            "title": "Query",
            "type": "string"
          },
          "device_id": {
            "anyOf": [
              {
                "maxLength": 64,
                "minLength": 1,
                "type": "string"
              },
              {
                "type": "null"
              }
            ],
            "default": null,
            "title": "Device Id"
          },
          "top_k": {
            "default": 3,
            "maximum": 10,
            "minimum": 1,
            "title": "Top K",
            "type": "integer"
          }
        },
        "required": [
          "query"
        ],
        "title": "SearchKnowledgeInput",
        "type": "object"
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "get_device",
      "description": "查询指定设备的档案和状态。",
      "parameters": {
        "additionalProperties": false,
        "properties": {
          "device_id": {
            "maxLength": 64,
            "minLength": 1,
            "title": "Device Id",
            "type": "string"
          }
        },
        "required": [
          "device_id"
        ],
        "title": "GetDeviceInput",
        "type": "object"
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "search_tickets",
      "description": "查询指定设备的工单；ACTIVE 表示待处理和处理中。",
      "parameters": {
        "additionalProperties": false,
        "properties": {
          "device_id": {
            "maxLength": 64,
            "minLength": 1,
            "title": "Device Id",
            "type": "string"
          },
          "status": {
            "anyOf": [
              {
                "enum": [
                  "OPEN",
                  "IN_PROGRESS",
                  "RESOLVED",
                  "CLOSED",
                  "ACTIVE"
                ],
                "type": "string"
              },
              {
                "type": "null"
              }
            ],
            "default": null,
            "title": "Status"
          },
          "limit": {
            "default": 10,
            "maximum": 100,
            "minimum": 1,
            "title": "Limit",
            "type": "integer"
          }
        },
        "required": [
          "device_id"
        ],
        "title": "SearchTicketsInput",
        "type": "object"
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "create_ticket",
      "description": "为指定设备创建一张待处理工单。",
      "parameters": {
        "additionalProperties": false,
        "description": "建单参数与服务使用相同的约束。",
        "properties": {
          "device_id": {
            "maxLength": 64,
            "minLength": 1,
            "title": "Device Id",
            "type": "string"
          },
          "issue_type": {
            "maxLength": 64,
            "minLength": 1,
            "title": "Issue Type",
            "type": "string"
          },
          "description": {
            "maxLength": 4000,
            "minLength": 1,
            "title": "Description",
            "type": "string"
          }
        },
        "required": [
          "device_id",
          "issue_type",
          "description"
        ],
        "title": "CreateTicketInput",
        "type": "object"
      }
    }
  }
]
```

</details>

## 返回结构

`success` 表示调用是否成功。成功时 `data` 承载业务结果，`error` 为空。失败时 `data` 为空，`error` 提供固定错误类别和说明。日期以协调世界时（UTC）保存，示例沿用数据库时间字符串。

| 错误类别 | 含义 |
| --- | --- |
| `VALIDATION_ERROR` | 必填字段、类型、长度、范围或额外字段不符合定义 |
| `NOT_FOUND` | 指定设备不存在 |
| `PERMISSION_DENIED` | 当前身份没有资源访问权 |
| `RETRIEVAL_ERROR` | 知识文件读取、向量生成或排序失败 |
| `DB_ERROR` | 查询、写入或提交数据库失败 |

## 隔离环境的实跑输出

以下 JSON 来自 `tests/test_tools.py::test_tool_examples`，使用临时 SQLite 库、模拟维修文档和本地假向量。建单生成的编号和时间每次可能不同。

### `search_knowledge`

成功

```json
{
  "success": true,
  "data": [
    {
      "chunk_id": "doc_cam_a100_offline_v2_page_001_chunk_001",
      "document_id": "doc_cam_a100_offline_v2",
      "document_title": "CAM-A100 摄像头离线排查规范（修订版）",
      "page_number": 1,
      "content": "> **【模拟数据】** 本文档为 IntelliOps 开发测试用的虚构 SOP，并非任何真实企业或厂商的维修资料。\n\n# CAM-A100 摄像头离线排查规范（修订版）\n- 文档编号：doc_cam_a100_offline_v2 ｜ 版本：v2.0（替代 v1.0）｜ 适用型号：CAM-A100 ｜ 范围：全员公开\n\n## 与 v1.0 的差异\n- 新增第 0 步：先在管理平台查看设备最近一次心跳时间，超过 24 小时直接按\"断电/断网\"处理。\n- 复位重启前必须先确认设备未处于固件升级中，避免变砖。\n\n## 排查步骤\n0. 查看最近心跳时间。\n1. 检查电源与 PoE 供电。\n2. 检查网线、交换机端口与路由器 DHCP 租约。\n3. 确认未在升级后，长按复位键 5 秒重启并等待 3 分钟。\n4. 仍离线：提交维修工单，附上心跳时间与已执行步骤。",
      "retrieval_score": 0.03278688524590164,
      "document_version": "v2.0",
      "applicable_model": "CAM-A100"
    }
  ],
  "error": null
}
```

失败

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RETRIEVAL_ERROR",
    "message": "知识检索失败。"
  }
}
```

### `get_device`

成功

```json
{
  "success": true,
  "data": {
    "device_id": "camera_001",
    "store_id": "store_003",
    "device_type": "camera",
    "model": "CAM-A100",
    "status": "offline"
  },
  "error": null
}
```

失败

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "NOT_FOUND",
    "message": "设备不存在。"
  }
}
```

### `search_tickets`

成功

```json
{
  "success": true,
  "data": [
    {
      "ticket_id": "TKT-0004",
      "issue_type": "persistent_alarm",
      "description": "（模拟）告警再次持续出现，运维处理中",
      "status": "IN_PROGRESS",
      "created_at": "2026-11-28T16:45:00"
    }
  ],
  "error": null
}
```

失败

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "PERMISSION_DENIED",
    "message": "无权访问该资源。"
  }
}
```

### `create_ticket`

成功

```json
{
  "success": true,
  "data": {
    "ticket_id": "12818bab00d04bd4819e9d8779a7e143",
    "status": "OPEN",
    "execution_result": {
      "success": true,
      "device_id": "camera_002",
      "store_id": "store_003",
      "reported_by": "u_s3_a",
      "created_at": "2026-12-04T02:10:40.815848"
    }
  },
  "error": null
}
```

失败

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "工具参数无效，请检查必填字段、类型和取值范围。"
  }
}
```
