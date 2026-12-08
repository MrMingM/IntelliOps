from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.models.device import Device


class DeviceRepository:
    """只负责读写 devices 表，不做权限判断（权限在 Service 层）。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get_by_id(self, device_id: str) -> Device | None:
        stmt = (
            select(Device)
            .options(joinedload(Device.store))
            .where(Device.id == device_id)
        )
        return self.session.scalars(stmt).first()

    def list_by_store(self, store_id: str) -> Sequence[Device]:
        stmt = (
            select(Device)
            .options(joinedload(Device.store))
            .where(Device.store_id == store_id)
            .order_by(Device.id)
        )
        return self.session.scalars(stmt).all()

    def list_all(self) -> Sequence[Device]:
        stmt = select(Device).options(joinedload(Device.store)).order_by(Device.id)
        return self.session.scalars(stmt).all()
