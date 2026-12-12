from sqlalchemy.orm import Session

from app.models.idempotency import IdempotencyRecord


class IdempotencyRepository:
    """幂等记录与工单共享调用方的 Session / 事务。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get_by_operation_id(self, operation_id: str) -> IdempotencyRecord | None:
        return self.session.get(IdempotencyRecord, operation_id)

    def add(self, record: IdempotencyRecord) -> IdempotencyRecord:
        self.session.add(record)
        self.session.flush()
        return record
