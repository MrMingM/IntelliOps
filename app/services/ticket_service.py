import hashlib
import json
from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import is_active_ticket_unique_violation, is_idempotency_pk_violation
from app.core.security import PermissionDenied, UserContext
from app.models.idempotency import IdempotencyRecord
from app.models.ticket import ACTIVE_TICKET_STATUSES, FINISHED_TICKET_STATUSES, Ticket
from app.repositories.idempotency_repo import IdempotencyRepository
from app.repositories.ticket_repo import TicketRepository
from app.services.device_service import DeviceService


def normalize_issue_type(issue_type: str) -> str:
    return issue_type.strip().lower()


CREATE_TICKET_OPERATION = "create_ticket"


def normalize_operation_id(operation_id: str | None) -> str | None:
    """仅接受可信调用方提供的元数据；None 表示无幂等保证的旧接口。"""
    if operation_id is None:
        return None
    if not isinstance(operation_id, str):
        raise ValueError("operation_id 必须为字符串")
    value = operation_id.strip()
    if not 1 <= len(value) <= 64:
        raise ValueError("operation_id 长度必须为 1~64")
    return value


def compute_request_hash(operation_type: str, payload: dict[str, Any]) -> str:
    """payload 应已完成业务字段校验和规范化。"""
    canonical = json.dumps(
        {"operation_type": operation_type, "payload": payload},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class NewTicket(BaseModel):
    """建单服务与工具共用的业务字段校验。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    device_id: str = Field(min_length=1, max_length=64)
    issue_type: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=4000)


class TicketView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    device_id: str
    store_id: str
    reported_by: str
    issue_type: str
    description: str
    status: str
    created_at: datetime


class TicketCreateOutcome(BaseModel):
    ticket: TicketView
    operation_id: str | None = None
    replayed: bool = False


class IdempotencyConflictError(Exception):
    """同一操作 ID 已被用于不同的操作类型或规范化请求参数。"""


class DuplicateActiveTicketError(Exception):
    def __init__(
        self, device_id: str, issue_type: str, existing_ticket: TicketView | None = None,
    ) -> None:
        super().__init__("同一设备已有同类未完成工单，未重复创建。"
                         if existing_ticket is not None
                         else "同类工单发生并发冲突，当前未能确认已有工单。")
        self.device_id = device_id
        self.issue_type = issue_type
        self.existing_ticket = existing_ticket


class DeviceTicketOverview(BaseModel):
    device_id: str
    active: list[TicketView]  # OPEN / IN_PROGRESS
    history: list[TicketView]  # RESOLVED / CLOSED

    @property
    def has_active_ticket(self) -> bool:
        return bool(self.active)


TicketStatusFilter = Literal["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED", "ACTIVE"]


class TicketService:
    """调用链：TicketService -> DeviceService（权限）+ TicketRepository -> tickets 表。"""

    def __init__(self, session: Session, user: UserContext) -> None:
        self.session = session
        self.user = user
        self.devices = DeviceService(session, user)
        self.tickets = TicketRepository(session)
        self.idempotency = IdempotencyRepository(session)

    def get_device_ticket_overview(self, device_id: str) -> DeviceTicketOverview:
        # 先校验设备存在且有权访问，再查工单：无权限时不会触达 tickets 表
        self.devices.get_device(device_id)
        active = self.tickets.list_by_device(device_id, ACTIVE_TICKET_STATUSES)
        history = self.tickets.list_by_device(device_id, FINISHED_TICKET_STATUSES)
        return DeviceTicketOverview(
            device_id=device_id,
            active=[TicketView.model_validate(t) for t in active],
            history=[TicketView.model_validate(t) for t in history],
        )

    def search_tickets(
        self, device_id: str, status: TicketStatusFilter | None = None, limit: int = 10
    ) -> list[TicketView]:
        self.devices.get_device(device_id)
        if status == "ACTIVE":
            statuses = ACTIVE_TICKET_STATUSES
        else:
            statuses = (status,) if status is not None else None
        tickets = self.tickets.list_by_device(
            device_id, statuses, limit,
            store_id=None if self.user.is_ops_admin else self.user.store_id,
        )
        return [TicketView.model_validate(ticket) for ticket in tickets]

    def _replay(self, record: IdempotencyRecord, request_hash: str) -> TicketCreateOutcome:
        # 必须先核对归属，再比较指纹或读取历史结果。
        if record.user_id != self.user.user_id:
            raise PermissionDenied("无权访问该资源")
        if record.operation_type != CREATE_TICKET_OPERATION or record.request_hash != request_hash:
            raise IdempotencyConflictError("操作标识已用于不同的业务请求。")
        return TicketCreateOutcome(
            ticket=TicketView.model_validate_json(record.response_json),
            operation_id=record.operation_id,
            replayed=True,
        )

    def verify_create_ticket_operation(
        self, operation_id: str, *, device_id: str, issue_type: str, description: str,
    ) -> TicketCreateOutcome | None:
        """只读核验：复用建单的规范化、安全检查及历史快照；从不写入。"""
        try:
            values = NewTicket(device_id=device_id, issue_type=issue_type, description=description)
            values = NewTicket(**{**values.model_dump(), "issue_type": normalize_issue_type(values.issue_type)})
            operation_id = normalize_operation_id(operation_id)
            if operation_id is None:
                raise ValueError("核验必须提供 operation_id")
            self.devices.get_device(values.device_id)
            request_hash = compute_request_hash(CREATE_TICKET_OPERATION, values.model_dump())
            record = self.idempotency.get_by_operation_id(operation_id)
            return None if record is None else self._replay(record, request_hash)
        finally:
            self.session.rollback()

    def create_ticket(
        self, device_id: str, issue_type: str, description: str, *,
        operation_id: str | None = None,
    ) -> TicketView:
        """兼容旧调用方：仍返回 TicketView；传入可信 ID 时同样具备幂等保护。"""
        return self.create_ticket_idempotent(
            device_id, issue_type, description, operation_id=operation_id,
        ).ticket

    def create_ticket_idempotent(
        self, device_id: str, issue_type: str, description: str, *,
        operation_id: str | None = None,
    ) -> TicketCreateOutcome:
        """本次调用独占 Session；工单和成功幂等记录仅在一个事务内提交。"""
        values = NewTicket(device_id=device_id, issue_type=issue_type, description=description)
        values = NewTicket(**{**values.model_dump(), "issue_type": normalize_issue_type(values.issue_type)})
        operation_id = normalize_operation_id(operation_id)
        request_hash = None
        commit_started = False
        try:
            device = self.devices.get_device(values.device_id)
            if operation_id is not None:
                request_hash = compute_request_hash(CREATE_TICKET_OPERATION, values.model_dump())
                record = self.idempotency.get_by_operation_id(operation_id)
                if record is not None:
                    outcome = self._replay(record, request_hash)
                    self.session.rollback()  # 只读事务，无需提交
                    return outcome

            existing = self.tickets.find_active_by_device_and_issue(device.id, values.issue_type)
            if existing is not None:
                raise DuplicateActiveTicketError(
                    device.id, values.issue_type, TicketView.model_validate(existing),
                )

            ticket = self.tickets.add(
                Ticket(
                    id=uuid4().hex,
                    device_id=device.id,
                    store_id=device.store_id,
                    reported_by=self.user.user_id,
                    issue_type=values.issue_type,
                    description=values.description,
                    status="OPEN",
                )
            )
            view = TicketView.model_validate(ticket)
            if operation_id is not None:
                self.idempotency.add(IdempotencyRecord(
                    operation_id=operation_id,
                    user_id=self.user.user_id,
                    operation_type=CREATE_TICKET_OPERATION,
                    request_hash=request_hash,
                    ticket_id=view.id,
                    response_json=view.model_dump_json(),
                ))
            outcome = TicketCreateOutcome(ticket=view, operation_id=operation_id)
            commit_started = True
            self.session.commit()
            return outcome

        except DuplicateActiveTicketError:
            self.session.rollback()
            if operation_id is None:
                raise
            # 首次幂等查询未命中，但预查发现工单：同一操作可能刚刚提交。
            try:
                device = self.devices.get_device(values.device_id)
                record = self.idempotency.get_by_operation_id(operation_id)
                if record is not None:
                    return self._replay(record, request_hash)
                existing = self.tickets.find_active_by_device_and_issue(device.id, values.issue_type)
                existing_view = TicketView.model_validate(existing) if existing is not None else None
                raise DuplicateActiveTicketError(device.id, values.issue_type, existing_view)
            finally:
                self.session.rollback()

        except IntegrityError as exc:
            self.session.rollback()
            if operation_id is None and not is_active_ticket_unique_violation(exc):
                raise
            try:
                # 在干净事务内先重新授权并重查幂等记录，而不是先判断业务冲突。
                record = None
                if operation_id is not None:
                    device = self.devices.get_device(values.device_id)
                    record = self.idempotency.get_by_operation_id(operation_id)
                active_conflict = is_active_ticket_unique_violation(exc)
                operation_conflict = is_idempotency_pk_violation(exc)
                if record is not None and (active_conflict or operation_conflict):
                    return self._replay(record, request_hash)
                if not active_conflict:
                    # 幂等主键冲突却找不到记录，或 FK/CHECK/其他主键等：保留原异常。
                    raise
                device = self.devices.get_device(values.device_id)
                existing = self.tickets.find_active_by_device_and_issue(device.id, values.issue_type)
                existing_view = TicketView.model_validate(existing) if existing is not None else None
                raise DuplicateActiveTicketError(device.id, values.issue_type, existing_view) from exc
            finally:
                self.session.rollback()

        except BaseException as exc:
            self.session.rollback()
            # 只在未尝试 commit 且 rollback 成功时，声明本次尝试未提交。
            # 一旦进入 commit，哪怕随后抛异常也绝不能推断未提交。
            if isinstance(exc, SQLAlchemyError) and not commit_started:
                exc.intelliops_confirmed_not_committed = True
            raise
