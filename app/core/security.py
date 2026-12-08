"""可信用户上下文与门店隔离判定。

UserContext 只能由后端（登录态 / 用户表）构造，绝不接受 LLM 或客户端自报的身份。
"""

from dataclasses import dataclass

ROLE_STORE_STAFF = "store_staff"
ROLE_OPS_ADMIN = "ops_admin"
VALID_ROLES = (ROLE_STORE_STAFF, ROLE_OPS_ADMIN)


class PermissionDenied(PermissionError):
    """越权访问。错误信息保持通用，不携带受保护资源的细节。"""


@dataclass(frozen=True)
class UserContext:
    user_id: str
    username: str
    role: str
    store_id: str | None = None

    def __post_init__(self) -> None:
        if self.role not in VALID_ROLES:
            raise ValueError(f"非法角色：{self.role!r}")
        if self.role == ROLE_STORE_STAFF and not self.store_id:
            raise ValueError("store_staff 必须绑定 store_id")

    @property
    def is_ops_admin(self) -> bool:
        return self.role == ROLE_OPS_ADMIN


def can_access_store(user: UserContext, store_id: str) -> bool:
    """ops_admin 在第一版可访问全部模拟门店；store_staff 只能访问所属门店。"""
    return user.is_ops_admin or user.store_id == store_id


def ensure_store_access(user: UserContext, store_id: str) -> None:
    if not can_access_store(user, store_id):
        raise PermissionDenied("无权访问该资源")
