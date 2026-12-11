from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.ticket import ACTIVE_TICKET_STATUSES, Ticket


class TicketRepository:
    """负责 tickets 表的查询和写入，事务由调用方管理。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get_by_id(self, ticket_id: str) -> Ticket | None:
        return self.session.get(Ticket, ticket_id)

    def list_by_device(
        self,
        device_id: str,
        statuses: Sequence[str] | None = None,
        limit: int | None = None,
        *,
        store_id: str | None = None,
    ) -> Sequence[Ticket]:
        """在限定门店和状态后，按创建时间倒序返回工单。"""
        stmt = select(Ticket).where(Ticket.device_id == device_id)
        if store_id is not None:
            stmt = stmt.where(Ticket.store_id == store_id)
        if statuses:
            stmt = stmt.where(Ticket.status.in_(statuses))
        stmt = stmt.order_by(Ticket.created_at.desc(), Ticket.id.desc())
        if limit is not None:
            stmt = stmt.limit(limit)
        return self.session.scalars(stmt).all()

    def find_active_by_device_and_issue(self, device_id: str, issue_type: str) -> Ticket | None:
        stmt = select(Ticket).where(
            Ticket.device_id == device_id,
            Ticket.issue_type == issue_type,
            Ticket.status.in_(ACTIVE_TICKET_STATUSES),
        )
        return self.session.scalars(stmt).one_or_none()

    def add(self, ticket: Ticket) -> Ticket:
        self.session.add(ticket)
        self.session.flush()
        return ticket
