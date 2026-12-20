"""业务工具适配器，负责校验输入并转换服务结果。"""

from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import PROJECT_ROOT
from app.core.security import PermissionDenied, UserContext
from app.rag.embedding import EmbeddingProvider
from app.rag.knowledge import KnowledgeService, RetrievalError
from app.services.knowledge import ScopedKnowledgeService
from app.services.device_service import DeviceNotFound, DeviceService
from app.services.ticket_service import (
    DuplicateActiveTicketError, IdempotencyConflictError, TicketCreateOutcome, TicketService, normalize_operation_id,
)
from app.tools.schemas import (
    CreateTicketInput,
    GetDeviceInput,
    SearchKnowledgeInput,
    SearchTicketsInput,
)

ErrorCode = Literal[
    "VALIDATION_ERROR", "NOT_FOUND", "PERMISSION_DENIED", "RETRIEVAL_ERROR", "DB_ERROR", "BUSINESS_CONFLICT", "IDEMPOTENCY_CONFLICT"
]
ToolData = dict[str, Any] | list[dict[str, Any]]
Input = TypeVar("Input", bound=BaseModel)


class ToolError(BaseModel):
    code: ErrorCode
    message: str


class ToolResult(BaseModel):
    success: bool
    data: ToolData | None = None
    error: ToolError | None = None
    confirmed_not_committed: bool = Field(default=False, exclude=True)


def _failure(code: ErrorCode, message: str) -> ToolResult:
    return ToolResult(success=False, error=ToolError(code=code, message=message))


class VerificationResult(BaseModel):
    """内部只读核验协议；NOT_FOUND 只表示没有查到成功记录。"""
    status: Literal["FOUND", "NOT_FOUND", "UNAVAILABLE", "PERMISSION_DENIED",
                    "IDEMPOTENCY_CONFLICT", "VALIDATION_ERROR", "DEVICE_NOT_FOUND"]
    data: dict[str, Any] | None = None


def _ticket_outcome_data(outcome: TicketCreateOutcome) -> dict[str, Any]:
    ticket = outcome.ticket
    return {
        "ticket_id": ticket.id,
        "status": ticket.status,
        "operation_id": outcome.operation_id,
        "idempotent_replay": outcome.replayed,
        "execution_status": "ALREADY_EXECUTED" if outcome.replayed else "SUCCESS",
        "execution_result": {
            "success": True,
            "device_id": ticket.device_id,
            "store_id": ticket.store_id,
            "reported_by": ticket.reported_by,
            "created_at": ticket.created_at.isoformat(),
        },
    }


class BusinessTools:
    """每次调用独占一个会话，调用者单独传入后端认证过的用户身份。"""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        embedding_provider: EmbeddingProvider | None = None,
        project_root: Path = PROJECT_ROOT,
    ) -> None:
        self.session_factory = session_factory
        self.embedding_provider = embedding_provider
        self.project_root = project_root

    def _invoke(
        self,
        arguments: object,
        schema: type[Input],
        action: Callable[[Session, Input], ToolData],
    ) -> ToolResult:
        try:
            values = schema.model_validate(arguments)
        except ValidationError:
            return _failure("VALIDATION_ERROR", "工具参数无效，请检查必填字段、类型和取值范围。")

        try:
            with self.session_factory() as session:
                data = action(session, values)
            return ToolResult(success=True, data=data)
        except DeviceNotFound:
            return _failure("NOT_FOUND", "设备不存在。")
        except PermissionDenied:
            return _failure("PERMISSION_DENIED", "无权访问该资源。")
        except RetrievalError:
            return _failure("RETRIEVAL_ERROR", "知识检索失败。")
        except IdempotencyConflictError:
            return _failure("IDEMPOTENCY_CONFLICT", "操作标识已用于不同的业务请求。")
        except DuplicateActiveTicketError as exc:
            ticket = exc.existing_ticket
            data = None if ticket is None else {"existing_ticket": {
                "ticket_id": ticket.id, "device_id": ticket.device_id,
                "issue_type": ticket.issue_type, "status": ticket.status,
                "created_at": ticket.created_at.isoformat(),
            }}
            return ToolResult(
                success=False, data=data,
                error=ToolError(code="BUSINESS_CONFLICT", message=str(exc)),
            )
        except SQLAlchemyError as exc:
            result = _failure("DB_ERROR", "数据库操作失败。")
            result.confirmed_not_committed = getattr(exc, "intelliops_confirmed_not_committed", False) is True
            return result

    def search_knowledge(self, arguments: object, *, user_context: UserContext, retrieval_scope=None) -> ToolResult:
        def search(session: Session, values: SearchKnowledgeInput) -> ToolData:
            options = {"embedding_provider": self.embedding_provider, "project_root": self.project_root}
            if retrieval_scope is None:
                service = KnowledgeService(session, user_context, **options)
                hits = service.search_knowledge(values.query, device_id=values.device_id, top_k=values.top_k)
            else:
                service = ScopedKnowledgeService(session, user_context, scope=retrieval_scope, **options)
                model, hits = service.search_scoped(values.query, top_k=values.top_k)
            evidence = [
                {
                    "chunk_id": chunk.chunk_id,
                    "document_id": chunk.document_id,
                    "document_title": chunk.document_title,
                    "page_number": chunk.page_number,
                    "content": chunk.content,
                    "retrieval_score": score,
                    "document_version": chunk.document_version,
                    "applicable_model": chunk.applicable_model,
                }
                for chunk, score in hits
            ]
            if retrieval_scope is None:
                return evidence
            versions_by_model: dict[str | None, set[str]] = {}
            for chunk, _ in hits:
                versions_by_model.setdefault(chunk.applicable_model, set()).add(chunk.document_version)
            multiple_versions = any(len(versions) > 1 for versions in versions_by_model.values())
            return {
                "retrieval_status": "EVIDENCE_FOUND" if evidence else "NO_APPLICABLE_EVIDENCE",
                "retrieval_scope": retrieval_scope.mode,
                "scope_source": retrieval_scope.source,
                "target_device_id": retrieval_scope.target_device_id,
                "target_model": model,
                "evidence": evidence,
                "multiple_versions_detected": multiple_versions,
                "version_notice": "检索到同型号的多个版本，请按各版本的适用条件核实。" if multiple_versions else None,
                "message": (None if evidence else
                            "未找到可确认适用于目标型号的维修规范，请勿使用其他型号文档替代。"),
            }
        return self._invoke(arguments, SearchKnowledgeInput, search)

    def get_device(self, arguments: object, *, user_context: UserContext) -> ToolResult:
        def get(session: Session, values: GetDeviceInput) -> ToolData:
            device = DeviceService(session, user_context).get_device(values.device_id)
            return {
                "device_id": device.id,
                "store_id": device.store_id,
                "device_type": device.device_type,
                "model": device.model,
                "status": device.status,
            }
        return self._invoke(arguments, GetDeviceInput, get)

    def search_tickets(self, arguments: object, *, user_context: UserContext) -> ToolResult:
        def search(session: Session, values: SearchTicketsInput) -> ToolData:
            tickets = TicketService(session, user_context).search_tickets(
                values.device_id, status=values.status, limit=values.limit
            )
            return [
                {
                    "ticket_id": ticket.id,
                    **ticket.model_dump(
                        mode="json", include={"issue_type", "description", "status", "created_at"}
                    ),
                }
                for ticket in tickets
            ]
        return self._invoke(arguments, SearchTicketsInput, search)

    def create_ticket(
        self, arguments: object, *, user_context: UserContext, operation_id: str | None = None,
    ) -> ToolResult:
        # operation_id 是后端元数据，不从 arguments 中提取，也不生成新 ID。
        try:
            operation_id = normalize_operation_id(operation_id)
        except ValueError:
            return _failure("VALIDATION_ERROR", "操作标识无效。")

        def create(session: Session, values: CreateTicketInput) -> ToolData:
            outcome = TicketService(session, user_context).create_ticket_idempotent(
                **values.model_dump(), operation_id=operation_id,
            )
            return _ticket_outcome_data(outcome)
        return self._invoke(arguments, CreateTicketInput, create)

    def verify_create_ticket_operation(
        self, arguments: object, *, user_context: UserContext, operation_id: str,
    ) -> VerificationResult:
        """使用新 Session 查询已提交结果，不作为 LLM 工具注册。"""
        try:
            values = CreateTicketInput.model_validate(arguments)
            operation_id = normalize_operation_id(operation_id)
            if operation_id is None:
                raise ValueError("核验必须提供 operation_id")
        except (ValidationError, ValueError):
            return VerificationResult(status="VALIDATION_ERROR")
        try:
            with self.session_factory() as session:
                outcome = TicketService(session, user_context).verify_create_ticket_operation(
                    operation_id, **values.model_dump(),
                )
            if outcome is None:
                return VerificationResult(status="NOT_FOUND")
            return VerificationResult(status="FOUND", data=_ticket_outcome_data(outcome))
        except PermissionDenied:
            return VerificationResult(status="PERMISSION_DENIED")
        except IdempotencyConflictError:
            return VerificationResult(status="IDEMPOTENCY_CONFLICT")
        except DeviceNotFound:
            return VerificationResult(status="DEVICE_NOT_FOUND")
        except SQLAlchemyError:
            return VerificationResult(status="UNAVAILABLE")
