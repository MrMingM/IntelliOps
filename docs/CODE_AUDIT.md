# 已有 AI 学习项目只读代码审查报告（面向 IntelliOps 迁移）

- **审查对象仓库路径：** `D:\AIProject\PythonProject`
- **目标新项目基准：** [PROJECT_SPEC.md](file:///d:/AIProject/PythonProject/PROJECT_SPEC.md)（IntelliOps：面向企业连锁门店设备巡检与异常处置的可靠性增强 Agent 系统）
- **审查日期：** 2026-12-01
- **审查性质：** 严格只读审查（未修改任何现有源码、配置、测试或数据文件；未读取 `.env` 真实密钥；未连接外部真实业务系统）

---

## 一、 核心结论速览（简单版）

用大白话概括当前仓库的家底：
这是一个**面向单人学习与概念验证（PoC）的单文档医疗问答与实验脚手架仓库**。它在“怎么把一份 PDF 切好、怎么用向量+关键词混合搜索找到段落、怎么防止大模型瞎编引用、怎么在不花钱调真实 API 的情况下做接口测试”这几件事上写得很扎实；但它**完全没有数据库、没有多用户和门店权限概念、没有可用于生产的 Agent 循环，且多处硬编码了“孕期女性心理健康专家共识”医疗文本**。

因此，在启动 **IntelliOps** 独立仓库时，不能整体复制仓库，而应采取**“拆零件迁入底层通用能力 + 全新设计业务数据、权限隔离与受控 Agent 执行层”**的策略：

| 审查序号 | 检查模块 | 迁移分类结论 | 一句话核心判断 |
| :--- | :--- | :--- | :--- |
| **模块 1** | FastAPI 程序入口与 `lifespan` 管理 | **需要适配** | `create_app` 工厂与启动挂载机制好用，但启动逻辑写死了加载“唯一一份孕期 PDF”，且根目录 `main.py` 是废弃练习桩（暂时不使用）。 |
| **模块 2** | 配置管理与 LLM / Embedding 客户端封装 | **需要适配**（其中 `EmbeddingService` **可以直接复用**） | 连接池缓存与分批向量化很稳，但缺少数据库/Agent 配置、未支持 Tool Calling 参数，且聊天报错会把底层异常直接甩给前端。 |
| **模块 3** | `GroundedQAService` 可信问答服务 | **需要适配** | 逐字核对原文引用的校验器非常值得复用，但服务本体写死了孕期医疗提示词，且每次检索都会全表扫描。 |
| **模块 4** | PDF 解析、Chunk 切分与 Metadata 结构 | **需要适配**（其中 `pdf_service.py` 底层解析基本可复用） | 清洗与按中文标点切句逻辑成熟，但元数据只有文件名和页码，完全不支持“文档版本、适用设备型号、门店权限范围”。 |
| **模块 5** | FAISS、BM25 与 RRF 混合检索实现 | **需要适配**（其中 `rrf_fusion` / `tokenize_zh` **可以直接复用**） | 混合打分算法本身干净无耦合，但检索器缺少“按门店权限和设备型号过滤”接口，且 `rag_service.py` 存在进程级全局变量污染。 |
| **模块 6** | Reranker 重排服务实际使用位置 | **暂时不使用** | **仅在离线评估脚本中使用，未接入线上问答接口**；依赖本地加载 PyTorch 深度模型，重且慢，不符合 IntelliOps 第一阶段需求。 |
| **模块 7** | 原生 Agent Loop 实现 | **建议重新实现** | 写在实验脚本里，硬性限制“每轮只准调 1 个工具、最多调 2 次”，报错直接崩溃，无权限上下文注入，无结构化调用轨迹（Trace）。 |
| **模块 8** | LangChain Agent 示例实现 | **暂时不使用** | 黑盒封装高，未在 `pyproject.toml` / `.venv` 中声明和安装依赖，且不符合 IntelliOps“原生 Loop -> LangGraph 受控工作流”路线。 |
| **模块 9** | LangGraph `StateGraph` 示例实现 | **建议重新实现** | 只是纯正则/关键词匹配的“算乘法/查人数/打招呼”三分支静态流程图，未接大模型、无循环、无规则拦截、无断点恢复（Checkpoint）。 |
| **模块 10** | 现有测试代码、Mock 方式与回归覆盖 | **需要适配** | `service_loader` 注入与免外部 API 的 Fake 测试模式非常优秀（实测 6/6 通过），但仅覆盖了 RAG 路由，缺少工具、权限、数据库和 Agent 测试。 |
| **模块 11** | 当前数据存储与用户/会话隔离方式 | **建议重新实现** | 纯内存字典与内存索引，重启即丢；无任何数据库与事务；仅靠明文 `session_id` 区分会话，任何人传相同 ID 即可越权串读他人记录。 |
| **模块 12** | 多文档、多用户权限隔离与运维写操作综合评估 | **建议重新实现**（架构层） | 现有架构是“单文档只读问答单体”，无法直接承载多门店隔离与工单写入事务，需按模块化分层在新仓库重构骨架。 |

---

## 二、 12 项核心模块逐项深度审查

### 模块 1：FastAPI 程序入口与 `lifespan` 管理
> **分类结论：`需要适配`**（注：仓库根目录的 [main.py](file:///d:/AIProject/PythonProject/main.py) 为早期入门废案，归类为 **`暂时不使用`**）

- **通俗理解：** `lifespan`（生命周期管理）就像门店开门营业前的“早班准备”和打烊时的“关灯清理”——服务启动时把耗时的知识库或数据库连接准备好挂在 `app.state` 上，所有请求共享使用，不用每次提问都重新读一遍 PDF。现有代码把这个“管家机制”搭好了，但早班准备的内容写死了“只找那本孕期共识 PDF”。
- **1. 实际文件路径：**
  - 真实入口：[src/main.py](file:///d:/AIProject/PythonProject/src/main.py)、[pyproject.toml](file:///d:/AIProject/PythonProject/pyproject.toml#L20-L21)、[src/routers/rag.py](file:///d:/AIProject/PythonProject/src/routers/rag.py)
  - 根目录冗余入口：[main.py](file:///d:/AIProject/PythonProject/main.py)
- **2. 类名或函数名：**
  - `src/main.py`：`create_app`、`lifespan`、`_load_grounded_qa_service`、`health`、`mock_chat`、`chat_endpoint`、`chat_stream_endpoint`、`extract_jd_endpoint`
  - `src/routers/rag.py`：`_get_qa_service`、`ask_grounded_question`
  - `main.py`：`ItemInput`、`Item`、`root`
- **3. 当前职责：**
  - `pyproject.toml` 通过 `entrypoint = "src.main:app"` 指定 `src/main.py` 为真实入口。
  - `create_app(service_loader)` 使用工厂模式创建 FastAPI 实例，支持在测试时注入自定义 `service_loader`；`lifespan` 通过 `asyncio.to_thread(loader)` 在后台线程完成 PDF 解析与向量建库，避免阻塞异步事件循环，并在退出时置空 `application.state.grounded_qa_service`。
  - 根目录 `main.py` 仅定义了内存字典 `items: dict[int, Item] = {}` 和 `GET /` 返回 Hello World，属于最初学 FastAPI 时留下的未完成脚本。
- **4. 复用/改造/弃用依据：**
  - **可复用部分：** `create_app` 接收外部依赖加载器（`service_loader`）的工厂设计，以及 `lifespan` + `asyncio.to_thread` 的异步资源初始化/回收写法，非常适合 IntelliOps 测试隔离与重资源管理。
  - **必须改造部分：** `_load_grounded_qa_service` 硬编码了单文件医疗 PDF 查找逻辑；且现有路由包含 `/api/extract-jd`、`/api/chat/mock` 等无关学习接口，缺少 IntelliOps 所需的身份鉴权依赖注入、数据库连接池生命周期管理及 Agent 任务路由。
  - **关键代码证据（[src/main.py](file:///d:/AIProject/PythonProject/src/main.py#L31-L72)）：**
    ```python
    def _load_grounded_qa_service() -> GroundedQAService:
        project_root = Path(__file__).resolve().parents[1]
        pdf_candidates = list(
            project_root.glob("*孕期女性心理健康专家共识*.pdf")
        )
        if len(pdf_candidates) != 1:
            raise FileNotFoundError(
                "项目根目录应当且仅有一个孕期女性心理健康专家共识 PDF；"
                f"当前找到 {len(pdf_candidates)} 个"
            )
    ...
    def create_app(
        service_loader: Callable[[], GroundedQAService] | None = None,
    ) -> FastAPI:
        loader = service_loader or _load_grounded_qa_service

        @asynccontextmanager
        async def lifespan(application: FastAPI):
            application.state.grounded_qa_service = await asyncio.to_thread(loader)
            yield
            application.state.grounded_qa_service = None
    ```
- **5. 潜在风险：**
  1. **硬编码单文档医疗文件：** 只要目录下没有该医疗 PDF 或放入多份设备维修手册，服务启动即抛 `FileNotFoundError` 崩溃。
  2. **模块导入期直接实例化：** [src/main.py](file:///d:/AIProject/PythonProject/src/main.py#L122) 末尾写有 `app = create_app()`，虽然 `lifespan` 在请求客户端进入上下文前不执行，但保持纯净工厂函数在多环境测试中更安全。
  3. **双 `main.py` 混淆风险：** 根目录 [main.py](file:///d:/AIProject/PythonProject/main.py#L8) 含有 `print(">>> 模块被加载了")`，若开发者误执行 `fastapi dev main.py` 会启动错误的空壳服务。
- **6. 迁入新项目前所需补充的测试：**
  - `lifespan` 启动时同时初始化模拟业务数据库（SQLite/PostgreSQL）与多份维修手册索引的启停集成测试。
  - 知识库或数据库未就绪时健康检查与 `503 Service Unavailable` 降级响应测试。
  - 全局路由级用户身份上下文依赖注入（拒绝缺失或伪造身份头）测试。

---

### 模块 2：配置管理（环境变量、`Settings`）与 LLM / Embedding 客户端封装
> **分类结论：整体 `需要适配`**（细分子模块：`EmbeddingService` **`可以直接复用`**；`Settings` 与 `LLMService` **`需要适配`**）

- **通俗理解：** 这一层负责两件事：一是把 `.env` 配置文件里的密钥、超时时间读进来校验好；二是建立跟大模型（聊天）和向量模型（把文字变数字数组）通信的网络连接池。目前连接池复用和分批转向量写得很好，但配置项不够 IntelliOps 用，而且聊天服务还没支持“让大模型调工具（Function Calling）”，报错时还会把系统内部错误原样吐给外部。
- **1. 实际文件路径：**
  - [src/config.py](file:///d:/AIProject/PythonProject/src/config.py)
  - [.env.example](file:///d:/AIProject/PythonProject/.env.example)
  - [src/services/llm_service.py](file:///d:/AIProject/PythonProject/src/services/llm_service.py)
  - [src/services/embedding_service.py](file:///d:/AIProject/PythonProject/src/services/embedding_service.py)
- **2. 类名或函数名：**
  - `src/config.py`：`Settings`、`get_settings`
  - `src/services/llm_service.py`：`get_async_openai_client`、`LLMService`（`_append_session_message`、`_build_messages`、`chat`、`chat_stream`）
  - `src/services/embedding_service.py`：`EmbeddingService`（`embed_texts`）
- **3. 当前职责：**
  - `get_settings()` 使用 `@lru_cache` 单例读取 `.env`，对 `PORT`、`LLM_TIMEOUT`（校验有限正数）、`LLM_MAX_RETRIES`（校验非负整数）做类型和边界检查，并提供 `EMBEDDING_*` 到 `LLM_*` 的自动回退。
  - `get_async_openai_client()` 使用 `@lru_cache` 缓存全局 `AsyncOpenAI` 异步客户端连接池，拦截未配置的占位符密钥。
  - `LLMService` 提供普通对话 `chat()` 与 SSE 流式对话 `chat_stream()`，并统计 `TokenUsage`。
  - `EmbeddingService` 使用同步 `OpenAI` 客户端按每批 64 条（`_EMBEDDING_BATCH_SIZE = 64`）调用 Embeddings 接口，校验返回向量数量与 `index` 顺序对齐。
- **4. 复用/改造/弃用依据：**
  - **`EmbeddingService` 可以直接复用：** 代码与具体业务完全解耦，具备空输入短路、64 条分批、返回索引越界校验和清晰的认证失败提示（见 [src/services/embedding_service.py](file:///d:/AIProject/PythonProject/src/services/embedding_service.py#L34-L65)）。
  - **`Settings` 需要适配：** 需补充 IntelliOps 必需的数据库连接串（`DATABASE_URL`）、Agent 受控运行参数（`MAX_LLM_CALLS`、`MAX_TOOL_CALLS`、`TOOL_TIMEOUT`），并将目前散落在 [src/main.py](file:///d:/AIProject/PythonProject/src/main.py#L26) 和 [src/services/reranker_service.py](file:///d:/AIProject/PythonProject/src/services/reranker_service.py#L25) 中裸调 `os.getenv` 的 `LOG_LEVEL`、`RAG_MIN_COSINE_SCORE` 统一收口至 `Settings`（契合 `PROJECT_SPEC.md` 5.4 节“运行参数配置化”）。
  - **`LLMService` 需要适配：** 需解耦删除全局内存 `SESSION_STORE`，移除调试态错误堆栈外泄逻辑，并封装支持 `tools` / `tool_choice` 的模型调用接口供原生 Agent Loop 与可观测性模块统一采集耗时与 Token 消耗。
  - **关键代码证据（[src/config.py](file:///d:/AIProject/PythonProject/src/config.py#L58-L70) 与 [src/services/llm_service.py](file:///d:/AIProject/PythonProject/src/services/llm_service.py#L113-L116)）：**
    ```python
    # src/config.py：默认回退为智谱 BigModel，但 .env.example 写的是 DeepSeek（无 embedding-3 接口）
    llm_base_url = os.getenv(
        "LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4/"
    ).strip()
    ...
    embedding_base_url=os.getenv("EMBEDDING_BASE_URL", llm_base_url),
    embedding_model=os.getenv("EMBEDDING_MODEL", "embedding-3"),
    ```
    ```python
    # src/services/llm_service.py：调试期遗留代码将内部异常类型与详情直接暴露给 HTTP 响应
    except Exception as e:
        traceback.print_exc()  # 1. 强制在控制台打印完整红色堆栈
        # 2. 或者直接把报错返回给前端页面（调试完记得改回）：
        raise HTTPException(status_code=502, detail=f"底层报错: {type(e).__name__} - {str(e)}")
    ```
- **5. 潜在风险：**
  1. **敏感内部异常信息泄露：** `LLMService.chat` 第 116 行留有明确注释“调试完记得改回”的排错代码，一旦底层抛出含请求 URL、内部路径或配置片段的异常，会直接通过 502 响应体返回给前端，违反 `PROJECT_SPEC.md` 5.1 节敏感信息保护要求。
  2. **`.env.example` 与默认 Embedding 服务冲突陷阱：** `.env.example` 将 `LLM_BASE_URL` 设为 `https://api.deepseek.com` 且未列出 `EMBEDDING_*` 变量；若开发者照抄 `.env.example`，`EmbeddingService` 会回退拿着 DeepSeek 的地址去调智谱的 `embedding-3` 模型，必然调用失败。
  3. **基础设施层耦合 Web 框架异常：** `get_async_openai_client()` 密钥无效时直接抛出 `fastapi.HTTPException(401)`，在离线评测脚本或 CLI 中调用时会抛出 HTTP 异常而非领域配置异常。
  4. **导入即产生副作用：** `src/config.py` 第 11 行在模块顶层直接执行 `load_dotenv(...)`，且 `get_settings()` 使用 `print(...)` 而非 `logger`。
- **6. 迁入新项目前所需补充的测试：**
  - 配置缺失、非法数值（负数重试、非数字超时、0 超时）及 `EMBEDDING_*` 独立配置与回退逻辑单元测试。
  - LLM 客户端超时（504）、限流（429）、鉴权失败（401）及未知异常脱敏兜底（验证不向客户端泄露原始堆栈）的 Mock 测试。
  - 带 `tools` 参数的 Chat Completions 响应（含单条与多条 `tool_calls`、Token 用量统计）解析单元测试。

---

### 模块 3：`GroundedQAService`（完整实现、引用校验机制、与检索层的耦合度）
> **分类结论：`需要适配`**（补充说明：同目录下的 [src/services/jd_extraction_service.py](file:///d:/AIProject/PythonProject/src/services/jd_extraction_service.py) 为招聘 JD 提取练习服务，归类为 **`暂时不使用`**）

- **通俗理解：** `GroundedQAService`（有据可查的可信问答服务）是为了防止大模型“一本正经胡说八道”而设计的：大模型不仅要给答案，还必须交出“抄自哪一页、哪一段、原话是什么”，然后由 Python 代码拿着放大镜逐字比对原文，对不上就打回重写一次，再对不上就直接拒答。这套**“放大镜验真机制”（`validate_citations`）非常宝贵**；但它目前把“搜索怎么搜”和“按孕期医疗共识回答”死死绑在了一个类里，需要拆开适配。
- **1. 实际文件路径：**
  - [src/services/grounded_qa_service.py](file:///d:/AIProject/PythonProject/src/services/grounded_qa_service.py)
  - 关联路由：[src/routers/rag.py](file:///d:/AIProject/PythonProject/src/routers/rag.py)
- **2. 类名或函数名：**
  - 数据契约：`GroundedAnswerStatus`、`CitationItem`、`GroundedAnswer`、`GroundedQARequest`、`GroundedQAResponse`、`CitationValidationError`
  - 引用核验函数：`_normalize_quote`、`validate_citations`
  - 核心服务类：`GroundedQAService`（`__init__`、`retrieve_with_metadata`、`retrieve`、`has_document`、`_system_prompt`、`_unanswerable`、`answer`）
- **3. 当前职责：**
  1. 在构造阶段接收 `FAISSVectorStore`，并在类内部自行实例化 `BM25Retriever(store.chunks)`。
  2. `retrieve_with_metadata` 执行 FAISS + BM25 检索并用 RRF 融合出 Top-5 证据块，同时计算 `max_faiss_score`。
  3. `answer` 先检查 `max_faiss_score < min_cosine_score`（默认 `0.50`），低于阈值直接短路拒答（不调大模型）；同时通过 `self._chunks_by_id` 白名单把非索引块隔离进 `<UNTRUSTED_TEST_INPUT>` 防御提示词注入（Prompt Injection，即文档里暗藏恶意指令企图劫持模型）。
  4. 调用大模型强制输出 JSON，经 Pydantic 校验后调用 `validate_citations` 核验：`answered` 必须有引用、拒答必须无引用、`chunk_id` 必须在本次可信召回中、`page_number` 必须一致、`quote` 经 NFKC 统一字符格式并去空白后必须是 Chunk 原文的连续子串；首次核验失败则把报错拼入上下文重试 1 次，仍失败则安全降级为 `unanswerable`。
- **4. 复用/改造/弃用依据：**
  - **高价值复用点：** `CitationItem`、`validate_citations`、`_normalize_quote` 原文子串硬核验机制、余弦阈值前置门控，以及“可信证据 vs 不可信输入 XML 标签隔离”思想，完全契合 `PROJECT_SPEC.md` 5.1/5.2 节“证据可靠性与提示词注入防护”。
  - **必须解耦与改造的原因：**
    1. **与检索层强耦合：** `GroundedQAService` 直接持有 `FAISSVectorStore` 并私自构建 `BM25Retriever`；而在 IntelliOps 中，RAG 检索是作为 Agent 的独立工具 `search_knowledge` 被调用的，Agent 还需要结合 `get_device` 和 `search_tickets` 的结果综合推理，不能把检索器锁死在一个单轮医疗问答类内部。
    2. **医疗领域文案硬编码：** 系统提示词与拒答话术全部写死为《中国孕期女性心理健康专家共识》及药物剂量限制。
    3. **检索实现采用全表扫描且仅支持单 `doc_id`：** 无法按用户的门店授权文档列表、设备型号、文档版本过滤。
  - **关键代码证据（[src/services/grounded_qa_service.py](file:///d:/AIProject/PythonProject/src/services/grounded_qa_service.py#L92-L119) 与 [L168-L188](file:///d:/AIProject/PythonProject/src/services/grounded_qa_service.py#L168-L188)、[L221-L227](file:///d:/AIProject/PythonProject/src/services/grounded_qa_service.py#L221-L227)）：**
    ```python
    # 1. 值得复用的确定性原文引用核验
    def validate_citations(response: GroundedAnswer, retrieved_chunks: Sequence[Chunk]) -> None:
        if response.status == GroundedAnswerStatus.ANSWERED and not response.citations:
            raise CitationValidationError("answered 状态必须至少包含一条引用")
        ...
        quote = _normalize_quote(citation.quote)
        content = _normalize_quote(chunk.content)
        if not quote or quote not in content:
            raise CitationValidationError(f"引用摘录不是 Chunk 原文：{citation.chunk_id}")
    ```
    ```python
    # 2. 检索耦合与全量扫描问题：每次查询将 top_k 设为全库总块数再在内存中过滤单个 doc_id
    faiss_top = self.store.search(embeddings[0], top_k=len(self.store.chunks))
    faiss_candidates = [
        item for item in faiss_top if doc_id is None or item[0].doc_id == doc_id
    ][: self.fetch_k]
    ```
    ```python
    # 3. 硬编码孕期共识提示词
    return (
        "你是一个严格依据《中国孕期女性心理健康专家共识》回答问题的助手。"
        "仅可将 TRUSTED_EVIDENCE 中明确陈述的事实作为证据；不得使用预训练记忆"
        "补全共识未提供的药物剂量、治疗建议、数值或结论..."
    )
    ```
- **5. 潜在风险：**
  1. **医疗提示词污染运维业务：** 若未彻底清理提示词，询问摄像头离线排障时会回答“根据现有共识无法回答该问题”。
  2. **多文档规模下性能退化：** `top_k=len(self.store.chunks)` 在单篇 14 页 PDF 上很快，但在多型号设备维修手册库扩大后会退化为每次请求对全量 Chunk 排序。
  3. **JSON 解析未兼容 Markdown 代码块：** 相比 `JDExtractionService._clean_json_response` 会剥离 ```` ```json ```` 围栏，`GroundedQAService.answer` 第 347 行直接 `GroundedAnswer.model_validate_json(content)`，部分开源/国产兼容模型即使设了 `response_format={"type": "json_object"}` 仍可能包裹代码块导致直抛 502。
  4. **缺少设备型号与版本核验：** 当前 `validate_citations` 只核对 `chunk_id`、`page_number` 和 `quote`，尚未核对所引用维修规范的“适用设备型号”是否与故障设备一致（`PROJECT_SPEC.md` 7.2 节重点要求）。
- **6. 迁入新项目前所需补充的测试：**
  - `validate_citations` 独立单元测试（覆盖全角/半角空白 NFKC 归一化、伪造 `chunk_id`、篡改页码、改写原文子串、首次失败触发重试成功、二次失败安全降级为 `unanswerable`）。
  - 证据适用性校验测试（如引用了 A 型号摄像头的维修手册去指导 B 型号摄像头排障时的拦截或告警测试）。

---

### 模块 4：PDF 解析、Chunk 切分与 Metadata 结构
> **分类结论：`需要适配`**

- **通俗理解：** 把厚厚的 PDF 维修手册拆成一小段一小段（Chunk）存入知识库时，每一小段都必须贴上一张“身份证标签”（Metadata 元数据）。现在的切分刀法很讲究（遇到中文句号、换行才切，不会把一句话硬劈成两半），但**“身份证标签”太简陋了，只写了文件名和第几页，没写这份手册是哪个版本的、给哪款摄像头用的、哪些门店员工能看**。
- **1. 实际文件路径：**
  - 元数据模型：[src/schemas.py](file:///d:/AIProject/PythonProject/src/schemas.py#L74-L98)
  - PDF 解析：[src/services/pdf_service.py](file:///d:/AIProject/PythonProject/src/services/pdf_service.py)
  - 文本切分：[src/services/chunking_service.py](file:///d:/AIProject/PythonProject/src/services/chunking_service.py)
- **2. 类名或函数名：**
  - `src/schemas.py`：`PageMetadata`、`ParsedPage`、`PDFParseReport`
  - `src/services/pdf_service.py`：`PDFParseError`、`_clean_page_text`、`parse_pdf`、`parse_pdf_bytes`
  - `src/services/chunking_service.py`：`Chunk`、`split_text`、`chunk_parsed_pages`、`_validate_chunk_settings`、`_next_boundary`（另有早期暴力计算函数 `_cosine_similarity`、`retrieve_top_k`，可弃用）
- **3. 当前职责：**
  - `pdf_service.py` 使用 `pypdf.PdfReader` 逐页提取文本，合并跨行连字符、压缩多余空白与连续空行，跳过少于 5 个有效字符的空白页/纯图页，并用文件内容 SHA256 前 12 位生成确定性 `doc_id`。
  - `chunking_service.py` 提供句子边界感知（优先按段落换行 `\n+`，其次按中文/英文句末标点 `[。！？!?；;]+`，最后按空格切分）与重叠窗口（`chunk_overlap`）切分，生成格式为 `{doc_id}_page_{page:03d}_chunk_{idx:03d}` 的 `Chunk`。
- **4. 复用/改造/弃用依据：**
  - **可复用部分：** `_clean_page_text`、`parse_pdf_bytes` 的容错解析（支持 `strict=False` 兼容非标 PDF 字典）与确定性哈希 ID，以及 `split_text` / `chunk_parsed_pages` 的中文句子感知切分算法，均简洁可靠。
  - **核查结论（扩展字段缺失）：** 经核对源码，`PageMetadata` 与 `Chunk` **完全不支持文档版本、适用设备型号、门店/角色权限范围等扩展字段**！而 [PROJECT_SPEC.md](file:///d:/AIProject/PythonProject/PROJECT_SPEC.md#L180) FR-03 明确要求检索返回“文档编号、文档名称、**版本、适用设备型号**、页码、文本内容及检索得分”，FR-07 要求限制在“用户有权访问的文档范围”内。
  - **关键代码证据（[src/schemas.py](file:///d:/AIProject/PythonProject/src/schemas.py#L74-L82) 与 [src/services/chunking_service.py](file:///d:/AIProject/PythonProject/src/services/chunking_service.py#L17-L24)）：**
    ```python
    # src/schemas.py：仅有基础文件与页码字段
    class PageMetadata(BaseModel):
        doc_id: str
        file_name: str
        page_number: int = Field(ge=1)
        total_pages: int = Field(ge=1)
        char_count: int = Field(ge=0)

    # src/services/chunking_service.py：冻结数据类，无任何业务与权限扩展字段
    @dataclass(frozen=True)
    class Chunk:
        chunk_id: str
        doc_id: str
        file_name: str
        page_number: int
        content: str
    ```
- **5. 潜在风险：**
  1. **越权知识泄露风险：** 没有门店/角色访问范围（如 `allowed_roles`、`store_scope`）字段，后端无法在 RAG 召回阶段拦截未授权内部文档进入模型上下文。
  2. **张冠李戴排障风险：** 没有 `device_type`、`device_model`、`doc_version`、`is_active` 字段，不同型号摄像头或旧版作废规范的排障步骤混在一起，极易误导门店员工执行错误操作。
  3. **纯扫描件与复杂表格丢失：** `pypdf` 仅能提取文字层，若运维手册中有纯图片页会被静默归入 `skipped_empty_pages`，表格跨列文本也可能错位（第一版模拟维修文档建议统一采用带规范文字层的 PDF 或 Markdown）。
- **6. 迁入新项目前所需补充的测试：**
  - 扩展元数据透传测试：验证 `doc_id`、`doc_version`、`device_type`、`device_model`、`store_scope`/`allowed_roles` 从文档入库、解析到每个 `Chunk` 完整保留且不可篡改。
  - 切分边界单元测试：`chunk_overlap >= chunk_size` 抛 `ValueError`、超长无标点设备日志行切分不死循环、空白页跳过页码记录准确性测试。

---

### 模块 5：FAISS 向量检索、BM25 关键词检索与 RRF 混合检索实现
> **分类结论：整体 `需要适配`**（细分子模块：`hybrid_retrieval.py` 中的 `rrf_fusion` / `tokenize_zh` **`可以直接复用`**；`FAISSVectorStore` 与 `BM25Retriever` **`需要适配`**；`rag_service.py` 中的 `_vector_store` / `answer_with_rag` **`暂时不使用`**）

- **通俗理解：** 为什么既要 FAISS（向量检索）又要 BM25（关键词检索）？因为员工问“画面花屏模糊怎么修”靠向量理解语义更准，但搜具体设备型号“IPC-HDW4433C-A”或报错码“ERR_502”靠关键词精确匹配更准。`RRF`（Reciprocal Rank Fusion，倒数排名融合）就是把两边排名的名次换算成分数加起来（第 1 名得 `1/61` 分，第 2 名得 `1/62` 分……），兼顾语义和精确词匹配。这套底层算法写得很扎实，但**缺少“先按员工权限和设备型号划定范围再搜索”的门禁能力**。
- **1. 实际文件路径：**
  - [src/services/rag_service.py](file:///d:/AIProject/PythonProject/src/services/rag_service.py)
  - [src/services/hybrid_retrieval.py](file:///d:/AIProject/PythonProject/src/services/hybrid_retrieval.py)
- **2. 类名或函数名：**
  - `src/services/hybrid_retrieval.py`：`tokenize_zh`、`BM25Retriever`（`__init__`、`search`）、`rrf_fusion`
  - `src/services/rag_service.py`：`FAISSVectorStore`（`__init__`、`add_chunks`、`search`）、`_vector_store`、`index_parsed_pages`、`answer_with_rag`
- **3. 当前职责：**
  - `FAISSVectorStore` 使用 `faiss.IndexFlatIP` 配合输入/查询向量 `faiss.normalize_L2` 实现精确余弦相似度检索，包含严格的维度、空数组与负 `top_k` 校验。
  - `tokenize_zh` 使用 `jieba.cut` 分词，剔除常见中文虚词/疑问词及纯标点空白符号（保留中英文实词与数字编号）；`BM25Retriever` 基于 `BM25Okapi` 打分并过滤 `score <= 0` 的无关项。
  - `rrf_fusion` 按公式 $\sum \frac{1}{k + \text{rank}}$（默认 $k=60$）融合两路候选，按 `chunk_id` 自动去重。
  - `rag_service.py` 后半部分的 `index_parsed_pages` 会重写模块级全局变量 `_vector_store`，`answer_with_rag` 为早期纯向量单轮问答实验函数。
- **4. 复用/改造/弃用依据：**
  - **`rrf_fusion` 与 `tokenize_zh` 可以直接复用：** 纯函数无状态、边界校验严密、与领域完全无关。
  - **`FAISSVectorStore` 与 `BM25Retriever` 需要适配：** 类的主体实现很干净，但 `search()` 方法目前只接受 `(query, top_k)`，不支持传入过滤条件（如 `allowed_doc_ids`、`device_model`、`store_id`）。在多门店权限隔离场景下，必须支持**检索内过滤（或候选集掩码过滤）**，否则若先只取全局 Top-20 再过滤权限，会出现**“截断饥饿”**（前 20 名恰好全是其他门店或未授权文档，过滤后剩 0 条，导致排在第 21 名的本门店合法维修规范被漏掉）。此外还需支持将索引序列化落盘缓存，避免每次重启重复付费调用 Embedding API。
  - **`_vector_store` 与 `answer_with_rag` 弃用不迁：** 避免进程级可变全局状态污染。
  - **关键代码证据（[src/services/rag_service.py](file:///d:/AIProject/PythonProject/src/services/rag_service.py#L13-L60) 与 [L70-L94](file:///d:/AIProject/PythonProject/src/services/rag_service.py#L70-L94)）：**
    ```python
    # 模块级可变全局状态：调用 index_parsed_pages 会直接覆盖全进程共享索引
    _vector_store: "FAISSVectorStore | None" = None
    ...
    def search(self, query_embedding: list[float], top_k: int = 3) -> list[tuple[Chunk, float]]:
        ...
        scores, indices = self.index.search(q_vec, top_k)  # 无元数据/权限过滤参数
    ```
- **5. 潜在风险：**
  1. **后置过滤导致的漏召回（Post-filtering Starvation）：** 未授权文档挤占 Top-K 名额，导致授权文档无法召回。
  2. **设备编号分词粘连/拆分细节：** 像 `camera_001` 或 `NVR-4108HS` 被 `jieba` 拆成 `['camera', '001']`（下划线作为标点被过滤），虽然查询和正文采用同一分词器能匹配上，但 `'001'` 这类泛化数字编号在多设备文档中容易造成高频词干扰，建议在分词或元数据精确过滤层配合 `device_model` 字段筛选。
  3. **重启重复计费与启动慢：** 纯内存建库无本地缓存，文档增多后每次重启服务或跑测试都要全量重算外部 Embedding。
- **6. 迁入新项目前所需补充的测试：**
  - 多门店与角色权限隔离检索测试：构造含门店 A 专属、门店 B 专属、管理员专属及全员公开文档的混合库，验证门店 A 员工在任何查询词下**绝不会召回**未授权 Chunk，且本门店合法 Chunk 不会被未授权高分文档挤出 Top-K。
  - 设备型号精确匹配 + 混合检索回归测试（验证含英文型号、故障码查询时 BM25 对 FAISS 的补充召回效果）。
  - `rrf_fusion` 去重、同分排序稳定性与空结果边界单元测试。

---

### 模块 6：Reranker 的实际使用位置核查
> **分类结论：`暂时不使用`**

- **通俗理解：** `Reranker`（Cross-Encoder 交叉编码器重排）就像是“复试考官”：初试（混合检索）选出 20 段话后，把“用户问题 + 每一段话”成对塞进一个本地深度学习模型里重新精细打分挑出前 5 名。**核查代码证实：这位“复试考官”目前只出现在离线跑分对比脚本里，根本没有接入线上 FastAPI 问答接口！**
- **1. 实际文件路径：**
  - 定义文件：[src/services/reranker_service.py](file:///d:/AIProject/PythonProject/src/services/reranker_service.py)
  - 唯一调用位置：[evaluation/eval_retrieval.py](file:///d:/AIProject/PythonProject/evaluation/eval_retrieval.py#L41)（及第 292、343 行）
- **2. 类名或函数名：**
  - `RerankerService`（`__init__`、`rerank`）
  - 调用函数：`evaluation.eval_retrieval.evaluate_dataset`
- **3. 当前职责（及核查铁证）：**
  - `RerankerService` 使用 `torch` + HuggingFace `transformers` 在本地加载 `BAAI/bge-reranker-base`（可通过 `RERANKER_MODEL` 环境变量覆盖），对候选列表 `Sequence[tuple[Chunk, float]]` 分批推理重排。
  - **位置核实结论：** 全仓库检索确认，[src/main.py](file:///d:/AIProject/PythonProject/src/main.py)、[src/routers/rag.py](file:///d:/AIProject/PythonProject/src/routers/rag.py)、[src/services/grounded_qa_service.py](file:///d:/AIProject/PythonProject/src/services/grounded_qa_service.py) **均未导入或调用 `RerankerService`**。线上 `/api/v1/rag/ask` 接口实际运行的是 `FAISS + BM25 + RRF Top-5`（对应评估方案 C）；`RerankerService` **仅在离线评估脚本 `evaluation/eval_retrieval.py` 中用于评测方案 `D: Hybrid + Reranker`**。
  - **关键代码证据（[evaluation/eval_retrieval.py](file:///d:/AIProject/PythonProject/evaluation/eval_retrieval.py#L291-L293) 与 [L342-L344](file:///d:/AIProject/PythonProject/evaluation/eval_retrieval.py#L342-L344)）：**
    ```python
    bm25_retriever = BM25Retriever(store.chunks)
    reranker = RerankerService()
    ...
    rerank_started = time.perf_counter()
    reranked_top5 = reranker.rerank(query, hybrid_top20, top_k=5)
    rerank_seconds.append(time.perf_counter() - rerank_started)
    ```
- **4. 复用/改造/弃用依据：**
  - **暂不迁入依据：**
    1. [PROJECT_SPEC.md](file:///d:/AIProject/PythonProject/PROJECT_SPEC.md#L180) FR-03 明确规定知识检索采用“FAISS、BM25 和 RRF 混合检索”，范围取舍原则（第 8 章）强调“对于不能直接解决当前核心问题的技术，暂不引入”。
    2. 引入 `RerankerService` 必须强依赖 `torch`（数 GB 体积）与 `transformers`，首次启动还需联网从 HuggingFace 下载数亿参数权重文件；在无 GPU 的普通开发机或 Docker 容器中，每次 Agent 调用 `search_knowledge` 工具都会增加显著的 CPU 推理延迟。
- **5. 潜在风险：**
  1. **当前虚拟环境依赖缺失：** 虽然 `pyproject.toml` 和 `uv.lock` 列出了 `transformers`，但经实查 `D:\AIProject\PythonProject\.venv\Lib\site-packages` 目录，当前 `.venv` 并未同步安装 `transformers`，直接导入 `RerankerService` 会报 `ModuleNotFoundError`。
  2. **阻塞事件循环与冷启动超时风险：** `__init__` 中同步执行 `AutoModelForSequenceClassification.from_pretrained(self.model_name)`，在国内无镜像环境下极易卡死或下载超时。
- **6. 迁入新项目前所需补充的测试：**
  - 本阶段**不迁入**新项目；若后续第 4 周优化阶段确有检索排序瓶颈需重新引入，需补充 Mock 模型权重的本地单元测试、CPU 延迟基准测试及超时降级回退到 RRF 结果的容错测试。

---

### 模块 7：原生 Agent Loop 实现（Tool Call 解析、分发、步数限制、错误处理、Trace 记录情况）
> **分类结论：`建议重新实现`**

- **通俗理解：** Agent Loop（智能体主循环）就是让大模型“看问题 -> 决定调哪个工具 -> 拿到工具结果 -> 再想下一步 -> 直到给出最终答复”的发动机。现有仓库里的 `run_agent` 只是一个为了做“查活动人数再算乘法”课后练习写的玩具循环：**大模型要是想同时查设备和查工单（一次调两个工具），它直接报错罢工；工具调满 2 次也直接报错崩溃；没有任何权限透传，也没有结构化的运行日志（Trace）**。
- **1. 实际文件路径：**
  - [experiments/day1_tool_calling.py](file:///d:/AIProject/PythonProject/experiments/day1_tool_calling.py#L138-L327)
- **2. 类名或函数名：**
  - 参数校验与工具：`MultiplyArgs`、`SearchKnowledgeArgs`、`multiply`、`search_knowledge_base`、`ALLOWED_TOOLS`
  - 测试替身类：`FakeToolCall`、`FakeMessage`、`FakeCompletions`
  - 原生循环主函数：`run_agent`、`compare_agents`
- **3. 当前职责（五大维度逐项核实）：**
  1. **Tool Call 解析：** 从 `response.choices[0].message.tool_calls` 提取调用请求，用 `json.loads(tool_call.function.arguments)` 解析 JSON，并调用 Pydantic 的 `validate_inputs` 严格校验参数（`extra="forbid", strict=True`）。**但第 260 行硬性规定 `len(tool_calls) != 1` 时直接抛 `ValueError` 拒绝多工具并发调用！**
  2. **工具分发：** 通过全局硬编码字典 `ALLOWED_TOOLS` 查找 `validator` 和同步 `executor`，仅支持 `multiply` 和 `search_knowledge_base`，不支持异步工具，也不支持注入后端可信用户身份（`user_id`、`role`、`store_id`）。
  3. **步数限制：** 仅统计 `tool_call_count`，默认 `max_tool_calls: int = 2`；达到上限时直接 `raise RuntimeError("工具调用次数超出本练习范围。")` 令任务崩溃，且无独立的 `max_llm_calls`（最大模型请求次数）限制。
  4. **错误处理：** **完全没有容错回传机制**——未注册工具、JSON 格式错误、参数校验失败或工具内部执行抛错时，全部直接向外抛出未捕获异常中断整个循环，不会将错误信息封装为 `role="tool"` 消息回传给模型修正，也不会输出受控的任务终止状态。
  5. **Trace 记录情况：** 仅有一个布尔开关 `trace_tools: bool = False`（用 `print` 打印两行文本）和一个可选的 `execution_counts: dict[str, int]` 计数器；**完全没有** `task_id`、用户标识、模型耗时、工具耗时、Token 消耗、参数脱敏、数据库状态变化及任务结束原因等结构化 Trace Log。
  - **关键代码证据（[experiments/day1_tool_calling.py](file:///d:/AIProject/PythonProject/experiments/day1_tool_calling.py#L260-L289)）：**
    ```python
    if len(tool_calls) != 1:
        raise ValueError(
            "本练习只处理一次 tool 调用；收到多条 tool_calls，超出练习范围。"
        )

    if tool_call_count >= max_tool_calls:
        raise RuntimeError("工具调用次数超出本练习范围。")

    tool_call = tool_calls[0]
    tool_name = tool_call.function.name
    tool_spec = ALLOWED_TOOLS.get(tool_name)
    if tool_spec is None:
        raise ValueError(f"未注册的工具：{tool_name}")
    ...
    validated = tool_spec["validator"](arguments)
    result = tool_spec["executor"](validated.model_dump())
    if trace_tools:
        print(f"Native tool call [{tool_call.id}] {tool_name}: {arguments}")
        print(f"Native tool result [{tool_call.id}]: {result}")
    ```
- **4. 复用/改造/弃用依据：**
  - **可借鉴的设计点：** ① 使用 `ConfigDict(extra="forbid", strict=True)` 严格校验工具入参；② 使用白名单注册表拦截未注册工具；③ `FakeToolCall` / `FakeCompletions` 离线排演多步对话的测试桩写法。
  - **必须重新实现的依据：** IntelliOps 的典型排障闭环（`get_device` -> `search_tickets` -> `search_knowledge` -> `create_ticket`）至少需要 4 次以上工具调用，且主流大模型常在单轮同时发出多个查询 `tool_calls`；此外，第一周 MVP 强制要求透传后端可信身份上下文、工具异常安全捕获反馈、明确的终止状态枚举以及与 `task_id` 绑定的完整结构化 Trace Log（[PROJECT_SPEC.md](file:///d:/AIProject/PythonProject/PROJECT_SPEC.md#L555-L570)）。
- **5. 潜在风险：**
  1. **顶层依赖污染导致无法独立导入：** `day1_tool_calling.py` 第 15–19 行在文件顶层无条件执行 `from langchain.agents import create_agent`，而项目 `.venv` 和 `pyproject.toml` 根本未安装 `langchain`，导致外部哪怕只想导入其中的 `run_agent` 或 `FakeCompletions` 也会立即触发 `ModuleNotFoundError`！
  2. **并行 Tool Call 协议不兼容：** 一旦模型返回 2 个 `tool_calls`，或者后续演进时只处理第 1 个而漏回传第 2 个 `tool_call_id` 的 `role="tool"` 消息，OpenAI 兼容接口下一轮请求会直接返回 400 协议错误。
  3. **缺少写操作结果核验：** 无法防止模型在工具返回失败时仍在自然语言回复中谎称“工单创建成功”。
- **6. 迁入新项目前所需补充的测试：**
  - 新实现的原生 Agent Loop 单元测试：单工具调用、单轮多工具并行调用与 `tool_call_id` 一一对应回传、多轮顺序工具调用（4 步闭环）。
  - 安全与异常边界测试：模型尝试调用未注册工具、生成的 JSON 损坏、参数类型错误、工具内部抛数据库/超时异常时的安全捕获与真实失败状态返回。
  - 资源限制测试：触发 `max_llm_calls`、`max_tool_calls` 及任务总超时后的优雅终止状态与完整 Trace Log 完整性断言。

---

### 模块 8：LangChain Agent 示例实现
> **分类结论：`暂时不使用`**

- **通俗理解：** 这是同一份实验脚本上半部分用 LangChain 高层封装接口（`create_agent`）写的“查活动人数算总费用”对比练习。它把内部循环藏在了框架黑盒里，而且连运行它所需的 `langchain` 安装包都没写进项目的依赖配置里。
- **1. 实际文件路径：**
  - [experiments/day1_tool_calling.py](file:///d:/AIProject/PythonProject/experiments/day1_tool_calling.py#L15-L136)
- **2. 类名或函数名：**
  - `multiply_tool`、`search_tool`、`report_tool_failure`（`@wrap_tool_call` 中间件）、`create_agent_for_project`、`ask_activity_fee_question`
- **3. 当前职责：**
  - 使用 `langchain_openai.ChatOpenAI` 与 `langchain.agents.create_agent` 装配两个玩具 `@tool`，挂载 `ToolCallLimitMiddleware(run_limit=max_tool_calls, exit_behavior="error")` 限制调用次数，解答固定的活动收费算术题。
- **4. 复用/改造/弃用依据：**
  - **弃用依据：** 根据 [PROJECT_SPEC.md](file:///d:/AIProject/PythonProject/PROJECT_SPEC.md#L355-L378) 的演进规划，第一周需要手写透明可控的**原生 Agent Loop**以暴露真实业务规则遵循缺陷并精确采集每一步 Trace；第二周则直接采用 **Runtime Policy Engine + LangGraph** 构建受控确定性工作流。高层黑盒的 `langchain.agents.create_agent` 既不利于第一周做底层诊断，也不适合第二周精细编排审批中断节点。
  - **关键代码证据（[experiments/day1_tool_calling.py](file:///d:/AIProject/PythonProject/experiments/day1_tool_calling.py#L15-L19) 与 [pyproject.toml](file:///d:/AIProject/PythonProject/pyproject.toml#L5-L18)）：**
    ```python
    # experiments/day1_tool_calling.py 依赖以下包，但 pyproject.toml / requirements.txt / uv.lock 均未声明！
    from langchain.agents import create_agent
    from langchain.agents.middleware import ToolCallLimitMiddleware, wrap_tool_call
    from langchain_core.messages import AIMessage, ToolMessage
    from langchain_core.tools import tool
    from langchain_openai import ChatOpenAI
    ```
- **5. 潜在风险：**
  1. **幽灵依赖（Undeclared Dependency）：** `pyproject.toml`、`requirements.txt`、`uv.lock` 以及 `.venv` 中均无 `langchain*` 包，在干净环境中根本无法运行。
  2. **黑盒状态不可控：** `exit_behavior="error"` 直接抛异常中断，难以嵌入后端可信权限上下文与细粒度审计日志。
- **6. 迁入新项目前所需补充的测试：**
  - 本模块**不迁入**新仓库，无需补充测试（新仓库应通过 CI 检查确保所有 import 的第三方包均在 `pyproject.toml` 中显式声明）。

---

### 模块 9：LangGraph `StateGraph` 示例实现
> **分类结论：`建议重新实现`**

- **通俗理解：** LangGraph 的真正威力是把“大模型灵活思考”和“程序死规矩（比如建工单前必须先检查有没有重复工单、敏感操作暂停等管理员审批）”画在一张带记忆存档（Checkpoint）的状态流程图里。但现有仓库里的 `day4_langgraph_workflow.py` **根本没接大模型**，只是一个用正则表达式看问题里有没有乘号 `×` 或“多少人”字样，然后走“计算器 / 查人数 / 打招呼”三条死路之一的入门语法演示。
- **1. 实际文件路径：**
  - [experiments/day4_langgraph_workflow.py](file:///d:/AIProject/PythonProject/experiments/day4_langgraph_workflow.py)
- **2. 类名或函数名：**
  - `WorkflowState`、`classify`、`select_route`、`calculator`、`rag_search`、`normal_answer`、`aggregate`、`build_workflow`、`main`
- **3. 当前职责：**
  - 定义 `TypedDict` 状态 `WorkflowState`，通过 `START -> classify -> (calculator | rag_search | normal_answer) -> aggregate -> END` 单向无环图（DAG），按正则 `MULTIPLICATION` 和关键词元组 `SEARCH_MARKERS` 分发三个示例问题。
- **4. 复用/改造/弃用依据：**
  - **重新实现依据：**
    1. **无 LLM 推理与动态多步循环：** 节点全是硬编码规则函数，无法处理复杂自然语言运维请求，也没有 `agent -> policy_check -> tool_node -> agent` 的循环边。
    2. **无 Runtime Policy Engine 与人工审批机制：** 没有前置规则校验节点，没有 `Checkpointer` 状态持久化，也没有 `interrupt` 暂停等待运维管理员审批与恢复执行的机制（[PROJECT_SPEC.md](file:///d:/AIProject/PythonProject/PROJECT_SPEC.md#L368-L390) 第二、三周核心目标）。
    3. **依赖未声明且反向耦合玩具脚本：** `langgraph` 同样未写入 `pyproject.toml` / `uv.lock` / `.venv`，且第 10 行直接 `from experiments.day1_tool_calling import multiply, search_knowledge_base`。
  - **关键代码证据（[experiments/day4_langgraph_workflow.py](file:///d:/AIProject/PythonProject/experiments/day4_langgraph_workflow.py#L30-L39)）：**
    ```python
    def classify(state: WorkflowState) -> dict[str, Route]:
        question = state["question"].strip()
        if not question:
            raise ValueError("问题不能为空")
        if MULTIPLICATION.search(question):
            return {"route": "math"}
        if any(marker in question for marker in SEARCH_MARKERS):
            return {"route": "search"}
        return {"route": "normal"}
    ```
- **5. 潜在风险：**
  1. **静态关键词路由极其脆弱：** 无法应对“3 号门店 camera_001 离线，先查原因再看有没有未完成工单”这类跨意图复合请求。
  2. **幽灵依赖导致无法导入运行：** `pyproject.toml` 与 `.venv` 均未安装 `langgraph`。
- **6. 迁入新项目前所需补充的测试：**
  - 第二周在 IntelliOps 新仓库正式引入 `langgraph`（显式声明版本依赖）并重新设计受控图后，需补充：
    - 正常多步查询与建单流转图测试；
    - Runtime Policy Engine 拦截违规写操作（如未查历史未完成工单就尝试建单、越权建单）的图状态断言测试；
    - 第三周基于持久化 `Checkpointer` 的人工审批中断（暂停）-> 管理员批准/驳回 -> 状态恢复执行测试。

---

### 模块 10：现有测试代码、Mock 方式及实际回归测试覆盖情况
> **分类结论：`需要适配`**（注：评估集 [pregnancy_mental_health_dataset.json](file:///d:/AIProject/PythonProject/evaluation/pregnancy_mental_health_dataset.json) 与 [dataset.json](file:///d:/AIProject/PythonProject/evaluation/dataset.json) 为非运维领域数据，归类为 **`暂时不使用`**）

- **通俗理解：** 测试最怕两件事：一是每次跑测试都要联网真花钱调大模型 API，又慢又不稳定；二是测试跑完把公共数据弄脏了。现有仓库里的 [test_rag_api.py](file:///d:/AIProject/PythonProject/evaluation/test_rag_api.py) 用了一种**非常聪明的“替身演员（Fake/Mock）”写法**——用假的模型和假的向量生成器代替真 API，不到 1 秒就能把接口的正常回答、低分拒答、参数错误、上游报错全验证一遍（本次审查已实跑验证 6 个测试 100% 通过！）。但这套测试目前只保护了 RAG 问答这一个角落，其他模块全是手工脚本。
- **1. 实际文件路径：**
  - 唯一离线自动化单元测试：[evaluation/test_rag_api.py](file:///d:/AIProject/PythonProject/evaluation/test_rag_api.py)
  - 需外部真实 API 的评估脚本：[evaluation/eval_retrieval.py](file:///d:/AIProject/PythonProject/evaluation/eval_retrieval.py)（含 `_compute_recall_hit`、`_compute_mrr`）、[evaluation/eval_grounded_qa.py](file:///d:/AIProject/PythonProject/evaluation/eval_grounded_qa.py)
  - 零散手工验证脚本：[experiments/day10_structured_lab.py](file:///d:/AIProject/PythonProject/experiments/day10_structured_lab.py)、[run_chunking_experiments.py](file:///d:/AIProject/PythonProject/run_chunking_experiments.py)、[test_run.py](file:///d:/AIProject/PythonProject/test_run.py)
- **2. 类名或函数名：**
  - `FakeGroundedQAService`、`api_client`、`GroundedRagApiTests`（6 个 `test_*` 方法，内含局部桩类 `FakeEmbeddings`、`FakeCompletions`、`FailingService`）
  - 检索指标计算：`_compute_recall_hit`、`_compute_mrr`（位于 `evaluation/eval_retrieval.py`）
- **3. 当前职责（Mock 方式与覆盖率核查）：**
  - **Mock 方式（两层替身）：**
    1. 路由层测试：通过 `create_app(service_loader=lambda: service)` 注入 `FakeGroundedQAService`，跳过耗时的本地 PDF 解析和外部 Embedding 请求，用 `FastAPI TestClient` 验证 HTTP 200 / 404 / 422 / 429 / 502 / 504 契约与延迟指标字段。
    2. 服务层联调测试：构建真实的 2 维 `FAISSVectorStore` 和 `BM25Retriever`，注入自定义 `FakeEmbeddings` 与返回 `SimpleNamespace` 模拟 OpenAI 响应结构的 `FakeCompletions`，在不发任何网络请求的前提下真实跑通 `GroundedQAService` 的余弦门控（0.45 拦截 vs 1.0 放行）和 JSON 契约校验失败转 502 逻辑。
  - **实际回归覆盖缺口：**
    - **已覆盖：** `/api/v1/rag/ask` 路由契约、空白 query 422、未知 `doc_id` 404、`max_faiss_score` 阈值短路、上游 HTTP 错误透传、模型输出缺字段返回 502。
    - **未纳入自动化回归覆盖：** `pdf_service`、`chunking_service`、`rrf_fusion` 排序细节、`validate_citations` 重试与降级分支、`LLMService`、`EmbeddingService` 分批逻辑、Agent Loop、用户权限隔离与数据库事务（均为 0% 单元测试覆盖）。
  - **关键代码证据（[evaluation/test_rag_api.py](file:///d:/AIProject/PythonProject/evaluation/test_rag_api.py#L75-L86) 与 [L235-L253](file:///d:/AIProject/PythonProject/evaluation/test_rag_api.py#L235-L253)）：**
    ```python
    @contextmanager
    def api_client():
        service = FakeGroundedQAService()
        app = create_app(service_loader=lambda: service)
        with TestClient(app) as client:
            yield client, service

    class GroundedRagApiTests(unittest.TestCase):
        def setUp(self) -> None:
            SESSION_STORE.clear()
    ```
- **4. 复用/改造/弃用依据：**
  - **可复用/借鉴部分：** `service_loader` 依赖替换模式、`FakeEmbeddings` / `FakeCompletions` 零网络消耗测试桩模式，以及 `eval_retrieval.py` 中的 Recall@K / Hit Rate@K / MRR@K 评估指标计算函数。
  - **需要适配改造部分：** 新仓库建议统一引入 `pytest` + `pytest-asyncio` 作为标准测试运行器（支持数据库临时库/事务回滚 Fixture 与参数化用例），建立独立的 `tests/` 目录，按 [PROJECT_SPEC.md](file:///d:/AIProject/PythonProject/PROJECT_SPEC.md#L241-L286) 补齐单元、集成、端到端与故障注入测试。
- **5. 潜在风险：**
  1. **“伪会话隔离”误导：** `test_invalid_query_unknown_document_and_session_isolation` 只验证了传入 `"session-a"` 和 `"session-b"` 会在全局字典里生成两个键，并未验证“用户 B 恶意传入 `session-a` 时是否会被拦截”，容易给开发者造成“已有隔离”的错觉。
  2. **依赖链与测试运行器缺失：** 项目未安装 `pytest`；且运行 `test_rag_api` 时触发 `StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated`。
  3. **`.venv` 环境可移植性脆弱：** 经查 [.venv/pyvenv.cfg](file:///d:/AIProject/PythonProject/.venv/pyvenv.cfg)，当前虚拟环境绑定了宿主机的外部绝对路径 `home = C:\Users\25313\.conda\envs\pythonproject`，且 `requirements.txt` 漏写了 `fastapi[standard]`（与 `pyproject.toml` 不一致）。
- **6. 迁入新项目前所需补充的测试：**
  - 四个核心运维工具（`get_device`、`search_knowledge`、`search_tickets`、`create_ticket`）的独立单元测试（正常、参数非法、设备不存在、跨门店越权拒绝、数据库写入状态核验）。
  - 检索与引用校验独立单元测试集。
  - 10～15 个具备独立初始数据库状态的端到端业务评测任务集（Baseline 诊断测试集）。

---

### 模块 11：当前数据存储方式（文件/内存/数据库）与用户/会话隔离方式
> **分类结论：`建议重新实现`**

- **通俗理解：** 现在的存储就像“写在白板上的便签，还没上锁”：① 服务器一重启，白板全擦光（没有数据库）；② 任何人只要走进房间报出便签编号（比如 `"session-001"`），就能看别人聊了什么、还能往别人的对话里塞话（完全没有账号身份和门店隔离）。这在企业连锁门店运维场景下是绝对不能接受的安全红线。
- **1. 实际文件路径：**
  - 会话内存存储：[src/services/llm_service.py](file:///d:/AIProject/PythonProject/src/services/llm_service.py#L13-L14)（及第 47–75 行）
  - 跨模块直接修改全局字典：[src/routers/rag.py](file:///d:/AIProject/PythonProject/src/routers/rag.py#L15)（及第 67–75 行）
  - 内存向量/关键词索引：[src/services/rag_service.py](file:///d:/AIProject/PythonProject/src/services/rag_service.py#L13)、[src/main.py](file:///d:/AIProject/PythonProject/src/main.py#L69)
  - 根目录示例内存字典：[main.py](file:///d:/AIProject/PythonProject/main.py#L20-L22)
- **2. 类名或函数名：**
  - 全局变量：`SESSION_STORE: dict[str, list[dict[str, str]]] = {}`、`MAX_HISTORY_LEN = 6`、`_vector_store`
  - 操作函数：`LLMService._append_session_message`、`LLMService._build_messages`、`ask_grounded_question`
- **3. 当前职责：**
  - **数据存储现状：** 仓库内**没有任何数据库引擎、ORM 模型、SQL 脚本或本地持久化存储**。PDF 源文件静态存放在磁盘根目录；解析后的 `Chunk`、FAISS 向量索引、BM25 倒排索引驻留在 `app.state` 进程内存中；多轮对话上下文驻留在模块级全局字典 `SESSION_STORE` 中（保留最近 6 条消息）。
  - **用户/会话隔离现状：** **零身份认证、零权限控制、零租户/门店隔离**。`ChatRequest` 和 `GroundedQARequest` 仅接收客户端自报的明文 `session_id`，不绑定任何 `user_id`、`role` 或 `store_id`。
  - **关键代码证据（[src/services/llm_service.py](file:///d:/AIProject/PythonProject/src/services/llm_service.py#L13-L14) 与 [src/routers/rag.py](file:///d:/AIProject/PythonProject/src/routers/rag.py#L67-L75)）：**
    ```python
    # src/services/llm_service.py：全进程共享的无鉴权内存字典
    SESSION_STORE: dict[str, list[dict[str, str]]] = {}
    MAX_HISTORY_LEN = 6
    ```
    ```python
    # src/routers/rag.py：路由层直接读写全局字典，无任何 user_id / store_id 归属校验
    history = SESSION_STORE.setdefault(payload.session_id, [])
    history.extend(
        [
            {"role": "user", "content": payload.query},
            {"role": "assistant", "content": answer.answer},
        ]
    )
    if len(history) > MAX_HISTORY_LEN:
        SESSION_STORE[payload.session_id] = history[-MAX_HISTORY_LEN:]
    ```
- **4. 复用/改造/弃用依据：**
  - **必须彻底重新实现：** [PROJECT_SPEC.md](file:///d:/AIProject/PythonProject/PROJECT_SPEC.md#L105-L120) 与 5.1/5.2 节明确要求：
    1. 必须建立真实的关系型业务数据库（存储门店 `stores`、用户 `users`、设备档案 `devices`、维修文档元数据 `documents`、维修工单 `tickets`、调用轨迹 `trace_logs` 及后续审批/任务状态）；
    2. 工单创建必须通过**数据库事务（Transaction）**保证原子性与一致性，失败自动回滚；
    3. 必须由后端可信身份机制确定当前用户的 `(user_id, role, store_id)`，门店员工严格隔离在所属 `store_id` 数据范围内，严禁依赖客户端自报的无主 `session_id` 或模型生成的身份参数。
- **5. 潜在风险：**
  1. **跨用户/跨门店横向越权与上下文污染：** 甲门店员工若使用或遍历常规 `session_id`（如 `session-001`），在 `/api/chat` 接口中会直接把乙门店员工的历史对话拼进自己的 Prompt 里读取出来。
  2. **无界内存增长导致 OOM（内存耗尽）：** `SESSION_STORE` 虽然限制了单个 `session_id` 最多 6 条消息，但**从未限制总键数，也没有过期淘汰（TTL）**；恶意请求不断生成随机 `session_id` 即可撑爆服务器内存。
  3. **多进程/重启不一致与并发竞争：** 开启多 Worker 部署时不同进程间的 `SESSION_STORE` 互不可见；单进程异步高并发下对同一列表 `extend` 与切片重赋值缺乏并发与事务保护。
- **6. 迁入新项目前所需补充的测试：**
  - 数据库初始化、外键完整性与工单创建事务提交/异常回滚单元测试。
  - 会话与业务数据归属隔离测试：验证门店 1 员工无法读取或续写门店 2 员工的会话、设备、工单与专属知识文档。
  - 每个评测任务执行前后的独立数据库状态重置（Fixture 隔离）测试。

---

### 模块 12：综合评估——现有代码结构是否适合多文档、多用户权限隔离和设备运维写操作业务场景
> **分类结论：架构层 `建议重新实现`（采用“精选底层组件迁入 + 新建分层受控架构”）**

- **通俗理解：** 把现有项目比作一间“单人自助图书阅览室”（只有一本书、谁进来看都行、只看不改），而 **IntelliOps** 是一个“连锁门店智能调度维修中心”（有很多本不同型号设备的维修手册、每个店员只能管自己店的设备、还要真刀真枪往系统里派维修工单且不能派重、不能派错）。阅览室里的“书架分类牌算法（混合检索）”和“摘抄核对器（引用校验）”可以搬去新中心继续用，但房屋承重结构（数据库、权限门禁、派单事务、Agent 调度中心和黑匣子监控）必须在新仓库里重盖。
- **1. 实际文件路径（全局架构涉及的核心文件）：**
  - 应用与路由层：[src/main.py](file:///d:/AIProject/PythonProject/src/main.py)、[src/routers/rag.py](file:///d:/AIProject/PythonProject/src/routers/rag.py)、[src/config.py](file:///d:/AIProject/PythonProject/src/config.py)、[src/schemas.py](file:///d:/AIProject/PythonProject/src/schemas.py)
  - 检索与问答层：[src/services/pdf_service.py](file:///d:/AIProject/PythonProject/src/services/pdf_service.py)、[src/services/chunking_service.py](file:///d:/AIProject/PythonProject/src/services/chunking_service.py)、[src/services/embedding_service.py](file:///d:/AIProject/PythonProject/src/services/embedding_service.py)、[src/services/rag_service.py](file:///d:/AIProject/PythonProject/src/services/rag_service.py)、[src/services/hybrid_retrieval.py](file:///d:/AIProject/PythonProject/src/services/hybrid_retrieval.py)、[src/services/grounded_qa_service.py](file:///d:/AIProject/PythonProject/src/services/grounded_qa_service.py)
  - 实验与依赖定义：[experiments/day1_tool_calling.py](file:///d:/AIProject/PythonProject/experiments/day1_tool_calling.py)、[experiments/day4_langgraph_workflow.py](file:///d:/AIProject/PythonProject/experiments/day4_langgraph_workflow.py)、[pyproject.toml](file:///d:/AIProject/PythonProject/pyproject.toml)、[requirements.txt](file:///d:/AIProject/PythonProject/requirements.txt)
- **2. 类名或函数名：**
  - 全局核心入口与边界：`create_app`、`_load_grounded_qa_service`、`GroundedQAService`、`FAISSVectorStore`、`BM25Retriever`、`SESSION_STORE`、`run_agent`、`build_workflow`
- **3. 当前职责（整体代码结构现状）：**
  - 采用扁平的 `src/routers + src/services` 两层轻量单体结构，围绕“启动时加载单份 PDF -> 内存构建向量与关键词索引 -> 提供无鉴权单轮/短记忆 HTTP 问答接口”运转；Agent 与工作流代码仅以一次性教学脚本形态散落在 `experiments/` 目录，且依赖管理存在 `pyproject.toml`、`requirements.txt` 与实际 import 三方不一致。
- **4. 复用/改造/弃用依据（三大核心业务维度评估）：**
  1. **是否适合多文档场景？——【当前不适合，需改造】**
     - 启动函数 `_load_grounded_qa_service` 强制断言根目录下只有 1 份孕期 PDF；`Chunk` 结构无设备型号与文档版本字段；`GroundedQAService` 每次检索对全量 Chunk 做线性过滤且只支持单个 `doc_id` 精确匹配，不支持多维修手册注册表与按设备型号集合检索。
  2. **是否适合多用户门店权限隔离场景？——【当前完全不适合，必须新建权限与数据层】**
     - 全仓库无 `UserContext(user_id, role, store_id)` 模型、无身份认证中间件/依赖项；`SESSION_STORE` 全员共享无归属校验；RAG 检索层无文档访问控制列表（ACL）过滤，无法阻止未授权门店或管理员专属文档进入模型上下文。
  3. **是否适合设备运维写操作业务场景？——【当前完全不具备，必须全新设计实现】**
     - 现有系统全部为只读文本生成，**零数据库、零事务、零业务写工具、零前置状态核验、零幂等防重控制、零运行时规则引擎（Runtime Policy Engine）、零结构化 Trace Log**。若直接在其上拼凑 `create_ticket` 写操作，极易发生跨店越权建单、重复派单、数据库脏写以及“工具执行失败但模型欺骗用户说已建单成功”的高危故障。
- **5. 潜在风险（若强行在原仓库原地扩写）：**
  1. **历史医疗逻辑与实验包袱拖累：** 孕期共识 PDF、招聘 JD 提取、注意力手写实验与幽灵依赖（未声明的 `langchain`/`langgraph`、未同步的 `transformers`、重达数 GB 的 CUDA/PyTorch 锁定包）会让新项目的依赖树臃肿脆弱、Docker 构建缓慢。
  2. **安全边界倒置风险：** 在没有确定性 `UserContext` 与 Repository 数据隔离层的基础上改写旧 Service，极易遗漏某一处查询条件导致越权漏洞。
- **6. 迁入新项目前所需补充的测试（新仓库架构级验收基线）：**
  - 端到端安全红线回归套件（门店员工跨店查设备、跨店查工单、跨店建工单、检索未授权手册 100% 拦截且错误提示不泄露受保护信息）。
  - 写操作一致性与防重测试（存在 `OPEN` 未完成工单时的行为追踪、数据库异常回滚后模型回复与真实库表状态一致性核验）。
  - 可观测性契约测试（每次 Agent 执行生成关联唯一 `task_id` 的完整 Trace 记录）。

---

## 三、 本地单元测试实际运行验证与验证状态说明

### 3.1 实际执行的测试命令与真实结果摘要

本次只读审查在不对仓库做任何修改的前提下，对仓库内的测试环境与唯一离线 Mock 单元测试模块 `evaluation.test_rag_api` 进行了实测验证：

#### （1）环境探测实况
- 仓库内不存在 `.git` 目录（当前目录尚未初始化 Git 仓库）。
- 仓库包含 `.venv` 虚拟环境目录，查看 [.venv/pyvenv.cfg](file:///d:/AIProject/PythonProject/.venv/pyvenv.cfg) 确认其底层解释器指向宿主机 `C:\Users\25313\.conda\envs\pythonproject`（Python 3.13.16）；宿主机系统全局 `python`（Anaconda Python 3.11.7）未安装项目所需的 `jieba` 等依赖，必须使用项目自身的 `.venv\Scripts\python.exe` 运行。
- 检查 `.venv\Lib\site-packages` 确认：已安装 `fastapi`、`faiss-cpu`、`jieba`、`rank-bm25`、`openai`、`pydantic`、`pypdf`、`httpx`、`torch`；**未安装** `pytest`、`langchain`、`langgraph`、`transformers`。

#### （2）离线 Mock 单元测试执行命令与结果
- **实际执行命令：**
  ```powershell
  D:\AIProject\PythonProject\.venv\Scripts\python.exe -m unittest discover -s D:\AIProject\PythonProject\evaluation -t D:\AIProject\PythonProject -p test_rag_api.py -v
  ```
- **真实运行结果摘要（退出码 `0`，6 个测试用例全部通过，耗时 `0.824s`，零外部 API 消耗）：**
  ```text
  test_answerable_request_returns_citation_and_metrics (evaluation.test_rag_api.GroundedRagApiTests.test_answerable_request_returns_citation_and_metrics) ... ok
  test_invalid_model_response_returns_502 (evaluation.test_rag_api.GroundedRagApiTests.test_invalid_model_response_returns_502) ... ok
  test_invalid_query_unknown_document_and_session_isolation (evaluation.test_rag_api.GroundedRagApiTests.test_invalid_query_unknown_document_and_session_isolation) ... ok
  test_real_hybrid_service_cosine_gate_and_llm_call (evaluation.test_rag_api.GroundedRagApiTests.test_real_hybrid_service_cosine_gate_and_llm_call) ... ok
  test_unanswerable_query_short_circuits_generation (evaluation.test_rag_api.GroundedRagApiTests.test_unanswerable_query_short_circuits_generation) ... ok
  test_upstream_http_error_is_returned_as_json (evaluation.test_rag_api.GroundedRagApiTests.test_upstream_http_error_is_returned_as_json) ... ok

  ----------------------------------------------------------------------
  Ran 6 tests in 0.824s

  OK
  ```
  *(附注：运行期间输出了一条 `StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated`，不影响测试通过，新仓库升级依赖版本时可一并关注。)*

#### （3）其他评估/实验脚本未运行的原因说明
1. `evaluation/eval_retrieval.py`、`evaluation/eval_grounded_qa.py`、`experiments/day9_inference_lab.py`、`experiments/day10_structured_lab.py`、`experiments/day13_faiss_rag_lab.py`、`run_chunking_experiments.py`、`test_run.py`、`module_2_3_attention_embedding.py`：均强依赖调用真实外部付费 LLM / Embedding API（且 `eval_retrieval.py` 额外依赖本地加载 HuggingFace `BAAI/bge-reranker-base` 模型，而 `.venv` 中缺少 `transformers` 包），按照本次任务约束不消耗外部付费 API、不强改环境。
2. `experiments/day1_tool_calling.py`、`experiments/day4_langgraph_workflow.py`：因顶层导入了未在项目依赖及 `.venv` 中安装的 `langchain` / `langgraph` 包，在不修改源码与环境的只读约束下无法直接执行。

---

### 3.2 结论证据边界严格区分

为确保工程严谨性，现将本报告所有结论按验证方式明确划分为三类：

| 验证维度 | 具体包含的结论范围 |
| :--- | :--- |
| **1. 经过真实运行验证的结论** | ① `src/main.py` 的 `create_app(service_loader)` 应用工厂与 `lifespan` 注入机制可正常工作；<br>② `/api/v1/rag/ask` 路由的请求参数校验（空白拒收 422、未知文档 404）、结构化响应指标及 JSON 日志打印正常；<br>③ `FAISSVectorStore`（L2 归一化内积余弦计算）、`BM25Retriever`（`jieba` 中文分词建模）、`rrf_fusion` 与 `GroundedQAService` 的余弦门控短路（`< 0.50` 拒答不调 LLM）、`validate_citations` 通过路径及模型契约违规转 502 错误处理均在项目 `.venv` 中真实跑通（6/6 通过）；<br>④ `.venv` 绑定外部 Conda 路径且缺失 `pytest` / `langchain` / `langgraph` / `transformers` 的环境现状已实测核实。 |
| **2. 来自静态代码审查的结论** | ① 全部 30 余个源码、配置与数据集文件的职责、耦合关系及硬编码检查（如 `_load_grounded_qa_service` 与 `_system_prompt` 硬编码孕期共识、`RerankerService` 仅在 `eval_retrieval.py` 调用而未接入线上接口）；<br>② `PageMetadata` 与 `Chunk` 缺少文档版本、适用设备型号、门店权限范围字段；<br>③ `SESSION_STORE` 与 `_vector_store` 存在进程级内存全局状态、无用户鉴权、无容量上限与越权串读风险；<br>④ `LLMService.chat` 第 116 行存在底层异常详情泄露隐患；<br>⑤ `day1_tool_calling.py` 原生 `run_agent` 存在单轮仅限 1 个 `tool_call`、最多 2 步直抛异常、无错误回传和无结构化 Trace Log 的设计局限；`day4_langgraph_workflow.py` 仅为纯正则静态三分支 Demo。 |
| **3. 目前尚未验证的内容** | ① 真实外部大模型（如 DeepSeek / 智谱 GLM）在多步骤运维工具调用（特别是单轮并发多工具调用、复杂排障长上下文）下的实际指令遵循率与幻觉率；<br>② 真实设备维修手册 PDF（含多型号参数表、故障码列表）在当前 `chunk_size=500, chunk_overlap=60` 切分参数与中文 `jieba` 分词下的实际混合检索召回率（Recall@5 / MRR@5）及最佳余弦拒答阈值（`0.50` 是否适用运维文档尚未验证）；<br>③ 并发请求下数据库事务锁竞争、幂等去重与后续 LangGraph `Checkpointer` 中断恢复的实际运行表现（待新仓库建设后通过实验验证）。 |

---

## 四、 《IntelliOps 迁移建议清单》

### 4.1 本次审查完整检查过的文件清单（共 33 个非敏感文件）

> 注：严格遵守安全红线，全程**未读取** `.env` 敏感密钥文件；`.idea/` 编辑器元数据与 `.pdf` 二进制正文不在源码修改审查之列（已通过解析代码与评估集核实其用途）。

- **项目配置与文档（7 个）：**
  - [pyproject.toml](file:///d:/AIProject/PythonProject/pyproject.toml)、[requirements.txt](file:///d:/AIProject/PythonProject/requirements.txt)、[uv.lock](file:///d:/AIProject/PythonProject/uv.lock)、[.venv/pyvenv.cfg](file:///d:/AIProject/PythonProject/.venv/pyvenv.cfg)、[.env.example](file:///d:/AIProject/PythonProject/.env.example)、[.gitignore](file:///d:/AIProject/PythonProject/.gitignore)、[README.md](file:///d:/AIProject/PythonProject/README.md)、[PROJECT_SPEC.md](file:///d:/AIProject/PythonProject/PROJECT_SPEC.md)
- **核心后端代码 `src/`（15 个）：**
  - [src/__init__.py](file:///d:/AIProject/PythonProject/src/__init__.py)、[src/main.py](file:///d:/AIProject/PythonProject/src/main.py)、[src/config.py](file:///d:/AIProject/PythonProject/src/config.py)、[src/schemas.py](file:///d:/AIProject/PythonProject/src/schemas.py)
  - [src/routers/__init__.py](file:///d:/AIProject/PythonProject/src/routers/__init__.py)、[src/routers/rag.py](file:///d:/AIProject/PythonProject/src/routers/rag.py)
  - [src/services/__init__.py](file:///d:/AIProject/PythonProject/src/services/__init__.py)、[src/services/llm_service.py](file:///d:/AIProject/PythonProject/src/services/llm_service.py)、[src/services/embedding_service.py](file:///d:/AIProject/PythonProject/src/services/embedding_service.py)、[src/services/pdf_service.py](file:///d:/AIProject/PythonProject/src/services/pdf_service.py)、[src/services/chunking_service.py](file:///d:/AIProject/PythonProject/src/services/chunking_service.py)、[src/services/rag_service.py](file:///d:/AIProject/PythonProject/src/services/rag_service.py)、[src/services/hybrid_retrieval.py](file:///d:/AIProject/PythonProject/src/services/hybrid_retrieval.py)、[src/services/reranker_service.py](file:///d:/AIProject/PythonProject/src/services/reranker_service.py)、[src/services/grounded_qa_service.py](file:///d:/AIProject/PythonProject/src/services/grounded_qa_service.py)、[src/services/jd_extraction_service.py](file:///d:/AIProject/PythonProject/src/services/jd_extraction_service.py)
  - [src/algrithom/__init__.py](file:///d:/AIProject/PythonProject/src/algrithom/__init__.py)、[src/algrithom/两数之和.py](file:///d:/AIProject/PythonProject/src/algrithom/%E4%B8%A4%E6%95%B0%E4%B9%8B%E5%92%8C.py)
- **实验与根目录脚本（9 个）：**
  - [main.py](file:///d:/AIProject/PythonProject/main.py)、[run_chunking_experiments.py](file:///d:/AIProject/PythonProject/run_chunking_experiments.py)、[test_run.py](file:///d:/AIProject/PythonProject/test_run.py)、[module_2_3_attention_embedding.py](file:///d:/AIProject/PythonProject/module_2_3_attention_embedding.py)
  - [experiments/day1_tool_calling.py](file:///d:/AIProject/PythonProject/experiments/day1_tool_calling.py)、[experiments/day4_langgraph_workflow.py](file:///d:/AIProject/PythonProject/experiments/day4_langgraph_workflow.py)、[experiments/day9_inference_lab.py](file:///d:/AIProject/PythonProject/experiments/day9_inference_lab.py)、[experiments/day10_structured_lab.py](file:///d:/AIProject/PythonProject/experiments/day10_structured_lab.py)、[experiments/day13_faiss_rag_lab.py](file:///d:/AIProject/PythonProject/experiments/day13_faiss_rag_lab.py)
- **测试与评估文件 `evaluation/`（6 个）：**
  - [evaluation/__init__.py](file:///d:/AIProject/PythonProject/evaluation/__init__.py)、[evaluation/test_rag_api.py](file:///d:/AIProject/PythonProject/evaluation/test_rag_api.py)、[evaluation/eval_retrieval.py](file:///d:/AIProject/PythonProject/evaluation/eval_retrieval.py)、[evaluation/eval_grounded_qa.py](file:///d:/AIProject/PythonProject/evaluation/eval_grounded_qa.py)、[evaluation/dataset.json](file:///d:/AIProject/PythonProject/evaluation/dataset.json)、[evaluation/pregnancy_mental_health_dataset.json](file:///d:/AIProject/PythonProject/evaluation/pregnancy_mental_health_dataset.json)

---

### 4.2 推荐优先迁入新仓库的通用模块清单

建议在新建 **IntelliOps** 独立仓库时，按以下顺序提取迁入并完成轻量适配（同时在 `pyproject.toml` 中剔除第一阶段不需要的 `torch` / `transformers` 重依赖，显著加快环境安装与容器构建）：

1. **`src/services/embedding_service.py`（`EmbeddingService`）——【直接复用】**
   - 原样保留 64 条分批请求、返回向量索引对齐校验与密钥回退逻辑；仅需在 `.env.example` 中显式补齐 `EMBEDDING_API_KEY`、`EMBEDDING_BASE_URL`、`EMBEDDING_MODEL` 说明。
2. **`src/services/hybrid_retrieval.py`（`tokenize_zh`、`rrf_fusion`、`BM25Retriever`）+ `src/services/rag_service.py` 中的 `FAISSVectorStore` 类——【核心算子直接复用 + 封装过滤适配】**
   - 只迁入这几个纯净类/函数（不迁 `_vector_store` 全局变量和 `answer_with_rag`）；在外层新建的 `KnowledgeService` 中增加**按用户授权文档范围与适用设备型号过滤**的逻辑，解决权限隔离与截断饥饿问题。
3. **`src/services/pdf_service.py` + `src/services/chunking_service.py`（`parse_pdf`、`split_text`、`chunk_parsed_pages`）——【轻量适配迁入】**
   - 保留 PDF 清洗、SHA256 `doc_id` 生成与中文句子边界感知重叠切分算法；在 `PageMetadata` 和 `Chunk` 上扩充 `doc_version`、`device_type`、`device_model`、`allowed_roles` / `store_scope` 元数据字段。
4. **`src/services/grounded_qa_service.py` 中的引用核验组件（`CitationItem`、`_normalize_quote`、`validate_citations`）——【抽离适配迁入】**
   - 抽离为独立的证据校验工具模块（如 `evidence_validator.py`），在保留“逐字连续子串 + 页码核验”基础上，追加“维修规范适用设备型号匹配校验”，服务于 `search_knowledge` 与最终处置建议验真。
5. **`src/config.py`（`Settings`）+ `src/services/llm_service.py`（`get_async_openai_client` 连接池模式）+ `src/main.py`（`create_app` / `lifespan` 骨架）——【适配迁入】**
   - 保留连接池缓存、配置数值边界校验与支持测试替身注入的 `create_app` 工厂模式；补充数据库与 Agent 运行上限配置，为 LLM 调用补齐 `tools` 参数与 Token/耗时采集，删除异常原文外泄代码。
6. **`evaluation/test_rag_api.py` 的无外部 API Mock 测试范式 + `evaluation/eval_retrieval.py` 的检索评估指标函数——【适配迁入 `tests/` 与 `eval/`】**
   - 沿用 `FakeEmbeddings`、`FakeCompletions` 与依赖注入隔离思想，迁移至 `pytest` 测试套件中。

---

### 4.3 绝对不应照搬的耦合模块及原因

| 严禁照搬的模块 / 代码 | 所在路径 | 不可照搬的核心原因 |
| :--- | :--- | :--- |
| **全局内存会话字典 `SESSION_STORE` 及路由直改逻辑** | `src/services/llm_service.py`、`src/routers/rag.py` | 无身份归属校验（任何人传相同 `session_id` 即可跨店串读他人记录）、无容量上限（存在 OOM 风险）、重启即丢、多进程不一致。必须改由数据库 + 可信 `UserContext` 实现。 |
| **全局可变向量库 `_vector_store` 与旧版 `answer_with_rag`** | `src/services/rag_service.py` | 进程级可变全局变量，重复调用 `index_parsed_pages` 会互相覆盖，破坏多任务测试隔离性。 |
| **硬编码孕期医疗逻辑的 `_load_grounded_qa_service` 与 `GroundedQAService._system_prompt`** | `src/main.py`、`src/services/grounded_qa_service.py` | 硬编码查找 `*孕期女性心理健康专家共识*.pdf`（非 1 份即启动崩溃），Prompt 与拒答文案写死医疗共识与药物剂量限制，且与检索层强耦合、每次查询全表扫描。 |
| **练习版原生 `run_agent` 循环** | `experiments/day1_tool_calling.py` | 顶层耦合未安装的 `langchain` 导入；硬性限制每轮仅处理 1 个 `tool_call` 且最多调用 2 次工具，超限或工具出错直接抛异常崩溃；无权限上下文注入、无结构化 Trace Log。 |
| **静态正则路由版 LangGraph 示例** | `experiments/day4_langgraph_workflow.py` | 仅靠正则匹配乘号与固定关键词走死分支，未接入 LLM、无循环边、无 Runtime Policy Engine 拦截、无 `Checkpointer` 与人工审批恢复能力。 |
| **调试态异常原文直出代码** | `src/services/llm_service.py`（第 114–116 行） | 将内部异常类名与报错详情直接装入 HTTP 502 返回给客户端，存在内部配置与路径信息泄露风险。 |
| **无关学习遗留代码与医疗/切分实验数据** | `main.py`、`src/services/jd_extraction_service.py`、`src/algrithom/`、`experiments/day9_*`、`day10_*`、`day13_*`、`module_2_3_*`、两份 PDF 及 `evaluation/*.json` | 与连锁门店设备巡检运维业务完全无关，迁入会造成新仓库职责混乱与测试噪音。 |
