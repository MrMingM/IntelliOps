from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.security import UserContext
from app.models.ticket import ACTIVE_TICKET_STATUSES, FINISHED_TICKET_STATUSES, Ticket
from app.repositories.ticket_repo import TicketRepository
from app.services.device_service import DeviceService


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

    def create_ticket(
        self, device_id: str, issue_type: str, description: str
    ) -> TicketView:
        """用本次调用独占的会话完成建单事务，并在提交后返回记录。"""
        values = NewTicket(device_id=device_id, issue_type=issue_type, description=description)
        try:
            device = self.devices.get_device(values.device_id)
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
            self.session.commit()
        except BaseException:
            self.session.rollback()
            raise
        return view
