from collections.abc import Sequence

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.security import UserContext
from app.models.document import Document


class DocumentRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get_by_id(self, document_id: str) -> Document | None:
        return self.session.get(Document, document_id)

    def list_accessible(
        self, user: UserContext, device_model: str | None = None
    ) -> Sequence[Document]:
        """在数据库层按可信用户身份过滤，未授权文档不会被查出。

        规则：ops_admin 可见全部；store_staff 仅可见 allowed_role='all'
        且（store_id 为空 或 等于本人门店）的文档。
        device_model 给定时，返回该型号专用文档 + 不限型号的通用文档。
        """
        stmt = select(Document)
        if not user.is_ops_admin:
            stmt = stmt.where(
                Document.allowed_role == "all",
                or_(Document.store_id.is_(None), Document.store_id == user.store_id),
            )
        if device_model is not None:
            stmt = stmt.where(
                or_(Document.device_model == device_model, Document.device_model.is_(None))
            )
        return self.session.scalars(stmt.order_by(Document.id)).all()
