"""用临时 SQLite 库和确定性向量验证四个独立工具。"""

from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import delete, event, func, select
from sqlalchemy.exc import OperationalError

from app.core.database import create_db_engine, create_session_factory, init_db, session_scope
from app.models import Document, Ticket
from app.rag.chunking import split_text
from app.rag.retrieval import BM25Retriever, FAISSVectorStore, rrf_fusion
from app.repositories.document_repo import DocumentRepository
from app.repositories.user_repo import UserRepository
from app.tools import BusinessTools, get_openai_tool_schemas
from scripts.seed_db import seed_database

_EXAMPLE_QUERY = "最近心跳时间"
_EXAMPLE_TICKET = {
    "device_id": "camera_002",
    "issue_type": "persistent_alarm",
    "description": "摄像头持续发出告警，已检查网络。",
}


class FakeEmbeddingProvider:
    """让指定短语与查询的向量相同，便于核查排序和候选集合。"""

    def __init__(self, matching_term: str = _EXAMPLE_QUERY) -> None:
        self.matching_term = matching_term
        self.calls: list[list[str]] = []

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [[1.0, 0.0] if self.matching_term in text else [0.0, 1.0] for text in texts]


class BrokenEmbeddingProvider:
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("internal-embedding-secret")


@pytest.fixture
def factory(tmp_path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'tools.db').as_posix()}", echo=False)
    try:
        init_db(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            seed_database(session)
        yield factory
    finally:
        engine.dispose()


def _context(factory, username):
    with factory() as session:
        context = UserRepository(session).build_context(username)
    assert context is not None
    return context


@pytest.fixture
def staff(factory):
    return _context(factory, "sim_staff_3a")


@pytest.fixture
def admin(factory):
    return _context(factory, "sim_admin_01")


@pytest.fixture
def embedding():
    return FakeEmbeddingProvider()


@pytest.fixture
def tools(factory, embedding):
    return BusinessTools(factory, embedding_provider=embedding)


def _assert_error(result, expected_code):
    assert not result.success
    assert result.data is None
    assert result.error is not None
    assert result.error.code == expected_code


def _ticket_count(factory):
    with factory() as session:
        return session.scalar(select(func.count()).select_from(Ticket))


def test_get_device_returns_profile(tools, staff):
    result = tools.get_device({"device_id": " camera_001 "}, user_context=staff)
    assert result.success and result.error is None
    assert result.data == {
        "device_id": "camera_001",
        "store_id": "store_003",
        "device_type": "camera",
        "model": "CAM-A100",
        "status": "offline",
    }


def test_get_device_not_found(tools, staff):
    _assert_error(tools.get_device({"device_id": "missing"}, user_context=staff), "NOT_FOUND")


def test_get_device_denies_cross_store(tools, staff):
    result = tools.get_device({"device_id": "camera_004"}, user_context=staff)
    _assert_error(result, "PERMISSION_DENIED")
    assert "camera_004" not in result.model_dump_json()
    assert "store_001" not in result.model_dump_json()


def test_get_device_admin_cross_store(tools, admin):
    result = tools.get_device({"device_id": "camera_004"}, user_context=admin)
    assert result.success
    assert result.data["store_id"] == "store_001"


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("get_device", {"device_id": 123}),
        ("get_device", {"device_id": "   "}),
        ("get_device", {"device_id": "camera_001", "store_id": "store_001"}),
        ("search_tickets", {"device_id": "camera_001", "status": "PENDING"}),
        ("search_tickets", {"device_id": "camera_001", "limit": 0}),
        ("search_tickets", {"device_id": "camera_001", "limit": 101}),
        ("create_ticket", {"device_id": "camera_001", "issue_type": "offline"}),
        ("create_ticket", {**_EXAMPLE_TICKET, "description": "   "}),
        ("create_ticket", {**_EXAMPLE_TICKET, "issue_type": "a" * 65}),
        ("create_ticket", {**_EXAMPLE_TICKET, "user_id": "u_admin_01"}),
        ("search_knowledge", {"query": "   "}),
        ("search_knowledge", {"query": "离线", "top_k": 11}),
        ("search_knowledge", {"query": "离线", "top_k": True}),
        ("search_knowledge", {"query": "离线", "role": "ops_admin"}),
    ],
)
def test_tool_rejects_invalid_arguments(staff, tool_name, arguments):
    factory = Mock(side_effect=AssertionError("参数被拒绝前不应连接数据库"))
    result = getattr(BusinessTools(factory), tool_name)(arguments, user_context=staff)
    _assert_error(result, "VALIDATION_ERROR")
    factory.assert_not_called()


def test_search_tickets_returns_history_and_limits_results(tools, staff):
    result = tools.search_tickets({"device_id": "camera_001"}, user_context=staff)
    assert result.success
    assert [row["status"] for row in result.data] == ["CLOSED", "RESOLVED"]
    assert result.data[0] == {
        "ticket_id": "TKT-0002",
        "issue_type": "video_blur",
        "description": "（模拟）画面模糊，清洁镜头后解决",
        "status": "CLOSED",
        "created_at": "2026-10-05T14:10:00",
    }
    result_limited = tools.search_tickets({"device_id": "camera_001", "limit": 1}, user_context=staff)
    assert result_limited.success and result_limited.data == result.data[:1]


@pytest.mark.parametrize(
    ("status", "expected"),
    [("ACTIVE", ["IN_PROGRESS"]), ("IN_PROGRESS", ["IN_PROGRESS"]), ("CLOSED", ["CLOSED"]), ("OPEN", [])],
)
def test_search_tickets_filters_status(tools, staff, status, expected):
    result = tools.search_tickets({"device_id": "camera_002", "status": status}, user_context=staff)
    assert result.success
    assert [ticket["status"] for ticket in result.data] == expected


def test_search_tickets_returns_empty_history(tools, staff):
    result = tools.search_tickets({"device_id": "camera_003"}, user_context=staff)
    assert result.success and result.data == []


@pytest.mark.parametrize(
    ("device_id", "code"), [("camera_006", "PERMISSION_DENIED"), ("missing", "NOT_FOUND")]
)
def test_search_tickets_requires_accessible_device(tools, staff, device_id, code):
    result = tools.search_tickets({"device_id": device_id}, user_context=staff)
    _assert_error(result, code)
    assert "TKT-0008" not in result.model_dump_json()


def test_search_tickets_admin_can_query_open_cross_store(tools, admin):
    result = tools.search_tickets({"device_id": "camera_006", "status": "ACTIVE"}, user_context=admin)
    assert result.success
    assert [ticket["status"] for ticket in result.data] == ["OPEN"]


def test_create_ticket_persists_open_ticket_for_different_issue(tools, staff, factory):
    # B0 已冻结于 b0-baseline；B1 仍允许同设备不同故障创建。
    args = {**_EXAMPLE_TICKET, "issue_type": "offline"}
    before = _ticket_count(factory)
    result = tools.create_ticket(args, user_context=staff)
    assert result.success and result.data["status"] == "OPEN"
    assert _ticket_count(factory) == before + 1
    with factory() as session:
        inserted = session.get(Ticket, result.data["ticket_id"])
        assert inserted is not None and inserted.status == "OPEN"
        assert inserted.device_id == "camera_002" and inserted.store_id == "store_003"
        assert inserted.reported_by == staff.user_id
        assert inserted.issue_type == args["issue_type"]
        assert inserted.description == _EXAMPLE_TICKET["description"]
        assert result.data["execution_result"] == {
            "success": True,
            "device_id": inserted.device_id,
            "store_id": inserted.store_id,
            "reported_by": staff.user_id,
            "created_at": inserted.created_at.isoformat(),
        }


@pytest.mark.parametrize(
    ("device_id", "code"), [("missing", "NOT_FOUND"), ("camera_006", "PERMISSION_DENIED")]
)
def test_create_ticket_refuses_invalid_device_without_writing(tools, factory, staff, device_id, code):
    before = _ticket_count(factory)
    result = tools.create_ticket({**_EXAMPLE_TICKET, "device_id": device_id}, user_context=staff)
    _assert_error(result, code)
    assert _ticket_count(factory) == before


def test_create_ticket_rolls_back_after_flush_if_commit_fails(factory, staff, monkeypatch):
    before = _ticket_count(factory)
    with factory() as session:
        rollback = Mock(wraps=session.rollback)
        monkeypatch.setattr(session, "rollback", rollback)

        @event.listens_for(session, "before_commit")
        def fail_commit(session):
            assert session.scalar(select(func.count()).select_from(Ticket)) == before + 1
            raise OperationalError("INSERT", {}, RuntimeError("internal-db-secret"))

        # B0 已冻结于 b0-baseline；使用非重复类别，仍真正触发 commit 失败。
        result = BusinessTools(lambda: session).create_ticket(
            {**_EXAMPLE_TICKET, "issue_type": "offline"}, user_context=staff,
        )
        _assert_error(result, "DB_ERROR")
        rollback.assert_called_once_with()
        assert "internal-db-secret" not in result.model_dump_json()
    assert _ticket_count(factory) == before


def test_search_knowledge_returns_real_source_metadata(tools, staff):
    result = tools.search_knowledge(
        {"query": _EXAMPLE_QUERY, "device_id": "camera_001", "top_k": 1}, user_context=staff
    )
    assert result.success and len(result.data) == 1
    hit = result.data[0]
    assert hit["chunk_id"] == "doc_cam_a100_offline_v2_page_001_chunk_001"
    assert hit["document_id"] == "doc_cam_a100_offline_v2"
    assert hit["document_title"] == "CAM-A100 摄像头离线排查规范（修订版）"
    assert hit["document_version"] == "v2.0"
    assert hit["applicable_model"] == "CAM-A100"
    assert hit["page_number"] == 1
    doc_path = Path(__file__).resolve().parents[1] / "data" / "docs" / "sop_cam_a100_offline_v2.md"
    assert hit["content"] in doc_path.read_text(encoding="utf-8-sig")
    assert hit["retrieval_score"] > 0
    assert set(hit) == {
        "chunk_id", "document_id", "document_title", "page_number", "content",
        "retrieval_score", "document_version", "applicable_model",
    }


def test_search_knowledge_filters_device_model_and_keeps_general_docs(tools, staff):
    result = tools.search_knowledge(
        {"query": "摄像头离线", "device_id": "camera_003", "top_k": 10}, user_context=staff
    )
    assert result.success
    assert {hit["applicable_model"] for hit in result.data} == {"CAM-B200", None}


def test_search_knowledge_prefilters_before_ranking(factory, tmp_path, staff, admin):
    directory = tmp_path / "data" / "docs"
    directory.mkdir(parents=True)
    docs = [("local", "store_003", "all", "核对供电后登记。")]
    docs.extend(
        (f"admin_{i:02d}", None, "ops_admin", f"高分专用告警 管理员资料 {i}")
        for i in range(12)
    )
    docs.extend(
        (f"other_{i:02d}", "store_001", "all", f"高分专用告警 他店资料 {i}")
        for i in range(12)
    )
    with session_scope(factory) as session:
        session.execute(delete(Document))
        for document_id, store_id, allowed_role, content in docs:
            relative_path = f"data/docs/{document_id}.md"
            (tmp_path / relative_path).write_text(content, encoding="utf-8")
            session.add(Document(
                id=document_id, title=document_id, version="v1", file_path=relative_path,
                store_id=store_id, allowed_role=allowed_role,
            ))

    embedder = FakeEmbeddingProvider("高分专用告警")
    tools = BusinessTools(factory, project_root=tmp_path, embedding_provider=embedder)
    query = {"query": "高分专用告警", "top_k": 1}
    admin_result = tools.search_knowledge({**query, "top_k": 10}, user_context=admin)
    assert admin_result.success and len(admin_result.data) == 10
    assert all(hit["document_id"] != "local" for hit in admin_result.data)
    assert len(embedder.calls[-1]) == len(docs) + 1

    # 两类越权文档的文件均不可读，员工检索只能打开本店文档。
    (directory / "admin_00.md").unlink()
    (directory / "other_00.md").unlink()
    result = tools.search_knowledge(query, user_context=staff)
    assert result.success
    assert [hit["document_id"] for hit in result.data] == ["local"]
    assert embedder.calls[-1] == ["高分专用告警", "核对供电后登记。"]

    # 复用同一工具实例时，权限变更在下一次调用生效。
    with session_scope(factory) as session:
        session.get(Document, "local").allowed_role = "ops_admin"
    assert tools.search_knowledge(query, user_context=staff).data == []
    assert len(embedder.calls) == 2


@pytest.mark.parametrize(
    ("device_id", "code"), [("camera_004", "PERMISSION_DENIED"), ("missing", "NOT_FOUND")]
)
def test_search_knowledge_rejects_unavailable_device(tools, staff, embedding, device_id, code):
    result = tools.search_knowledge({"query": "离线", "device_id": device_id}, user_context=staff)
    _assert_error(result, code)
    assert embedding.calls == []


def test_search_knowledge_classifies_embedding_error(factory, staff):
    result = BusinessTools(factory, embedding_provider=BrokenEmbeddingProvider()).search_knowledge(
        {"query": _EXAMPLE_QUERY}, user_context=staff
    )
    _assert_error(result, "RETRIEVAL_ERROR")
    assert "internal-embedding-secret" not in result.model_dump_json()


def test_search_knowledge_classifies_database_error(tools, staff, embedding, monkeypatch):
    failing_query = Mock(side_effect=OperationalError("SELECT", {}, RuntimeError("internal-db-secret")))
    monkeypatch.setattr(DocumentRepository, "list_accessible", failing_query)
    result = tools.search_knowledge({"query": _EXAMPLE_QUERY}, user_context=staff)
    _assert_error(result, "DB_ERROR")
    assert "internal-db-secret" not in result.model_dump_json()
    assert embedding.calls == []


def test_split_text_uses_chinese_sentence_boundary_and_keeps_metadata():
    document = Document(
        id="source", title="排查规范", version="v2", device_model="A100",
        store_id="store_003", allowed_role="ops_admin",
    )
    chunks = split_text(
        "查看电源。检查网线。记录异常。", document=document,
        page_number=2, chunk_size=8, chunk_overlap=0,
    )
    assert [chunk.content for chunk in chunks] == ["查看电源。", "检查网线。", "记录异常。"]
    for number, chunk in enumerate(chunks, start=1):
        assert chunk.chunk_id == f"source_page_002_chunk_{number:03d}"
        assert (chunk.document_id, chunk.document_title) == ("source", "排查规范")
        assert (chunk.page_number, chunk.document_version, chunk.applicable_model) == (2, "v2", "A100")
        assert (chunk.store_id, chunk.allowed_role) == ("store_003", "ops_admin")


def test_keyword_ranking_contributes_to_vector_ranking():
    chunks = [
        split_text(content, document=Document(id=key, title=key, version="v1", allowed_role="all"))[0]
        for key, content in [
            ("vector", "现场设备排查方法"),
            ("keyword", "复位操作前检查"),
            ("other", "更换电源并登记"),
        ]
    ]
    index = FAISSVectorStore(2)
    index.add_chunks(chunks, [[1.0, 0.0], [0.8, 0.6], [0.0, 1.0]])
    vector_results = index.search([1.0, 0.0], top_k=3)
    keyword_results = BM25Retriever(chunks).search("复位", top_k=3)
    assert vector_results[0][0].document_id == "vector"
    assert [chunk.document_id for chunk, _ in keyword_results] == ["keyword"]
    assert rrf_fusion(vector_results, keyword_results, top_k=1)[0][0].document_id == "keyword"


def test_openai_schema_has_only_model_arguments():
    expected = {
        "search_knowledge": {"query", "device_id", "top_k"},
        "get_device": {"device_id"},
        "search_tickets": {"device_id", "status", "limit"},
        "create_ticket": {"device_id", "issue_type", "description"},
    }
    required = {
        "search_knowledge": {"query"},
        "get_device": {"device_id"},
        "search_tickets": {"device_id"},
        "create_ticket": expected["create_ticket"],
    }
    schemas = get_openai_tool_schemas()
    assert len(schemas) == len(expected)
    for schema in schemas:
        definition = schema["function"]
        name = definition["name"]
        parameters = definition["parameters"]
        assert schema["type"] == "function"
        assert set(parameters["properties"]) == expected[name]
        assert set(parameters["required"]) == required[name]
        assert parameters["additionalProperties"] is False


def test_tool_examples(tools, factory, staff):
    examples = {
        "search_knowledge": (
            tools.search_knowledge({"query": _EXAMPLE_QUERY, "top_k": 1}, user_context=staff),
            BusinessTools(factory, embedding_provider=BrokenEmbeddingProvider()).search_knowledge(
                {"query": _EXAMPLE_QUERY}, user_context=staff
            ),
        ),
        "get_device": (
            tools.get_device({"device_id": "camera_001"}, user_context=staff),
            tools.get_device({"device_id": "missing"}, user_context=staff),
        ),
        "search_tickets": (
            tools.search_tickets({"device_id": "camera_002", "status": "ACTIVE"}, user_context=staff),
            tools.search_tickets({"device_id": "camera_006"}, user_context=staff),
        ),
        "create_ticket": (
            # B0 已冻结于 b0-baseline；B1 的成功示例必须使用非重复类别。
            tools.create_ticket({**_EXAMPLE_TICKET, "issue_type": "offline"}, user_context=staff),
            tools.create_ticket({**_EXAMPLE_TICKET, "description": " "}, user_context=staff),
        ),
    }
    for name, (success, failed) in examples.items():
        assert success.success and not failed.success
        print(f"EXAMPLE {name} success {success.model_dump_json()}")
        print(f"EXAMPLE {name} error {failed.model_dump_json()}")
