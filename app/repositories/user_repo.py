from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import UserContext
from app.models.user import User


class UserRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get_by_username(self, username: str) -> User | None:
        return self.session.scalars(select(User).where(User.username == username)).first()

    def build_context(self, username: str) -> UserContext | None:
        """从用户表构造可信 UserContext（后续由登录态替代 username 入参）。"""
        user = self.get_by_username(username)
        if user is None:
            return None
        return UserContext(
            user_id=user.id, username=user.username, role=user.role, store_id=user.store_id
        )
