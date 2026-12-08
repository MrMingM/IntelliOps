from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.core.security import PermissionDenied, UserContext, ensure_store_access
from app.repositories.device_repo import DeviceRepository


class DeviceNotFound(LookupError):
    def __init__(self, device_id: str) -> None:
        super().__init__(f"设备不存在：{device_id}")
        self.device_id = device_id


class DeviceView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    store_id: str
    store_name: str
    device_type: str
    model: str
    status: str


def _to_view(device) -> DeviceView:
    return DeviceView(
        id=device.id,
        store_id=device.store_id,
        store_name=device.store.name,
        device_type=device.device_type,
        model=device.model,
        status=device.status,
    )


class DeviceService:
    """调用链：DeviceService -> DeviceRepository -> Session -> devices 表。

    user 必须是后端构造的可信 UserContext；门店隔离在这里强制执行。
    """

    def __init__(self, session: Session, user: UserContext) -> None:
        self.devices = DeviceRepository(session)
        self.user = user

    def get_device(self, device_id: str) -> DeviceView:
        device = self.devices.get_by_id(device_id)
        if device is None:
            raise DeviceNotFound(device_id)
        ensure_store_access(self.user, device.store_id)  # 越权 -> PermissionDenied
        return _to_view(device)

    def list_devices(self, store_id: str | None = None) -> Sequence[DeviceView]:
        if self.user.is_ops_admin:
            devices = (
                self.devices.list_by_store(store_id) if store_id else self.devices.list_all()
            )
        else:
            if store_id is not None and store_id != self.user.store_id:
                raise PermissionDenied("无权访问该资源")
            devices = self.devices.list_by_store(self.user.store_id)
        return [_to_view(d) for d in devices]
