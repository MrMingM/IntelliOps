"""面向受控 Agent 的维修证据检索，复用冻结的检索实现。"""

from app.rag.knowledge import KnowledgeService, RetrievalError
from app.rag.scope import RetrievalScope
from app.repositories.document_repo import DocumentRepository


class _ScopedDocuments(DocumentRepository):
    def __init__(self, session, scope: RetrievalScope):
        super().__init__(session)
        self.scope = scope
        self.effective_model: str | None = None

    def list_accessible(self, user, device_model=None):
        self.effective_model = device_model
        # A device may have been replaced since the policy last verified it.
        if self.scope.target_model is not None and self.scope.target_model != device_model:
            return []
        return [
            doc for doc in super().list_accessible(user, device_model)
            if doc.id.strip() and doc.version.strip()
            and (self.scope.include_general_docs or doc.device_model is not None)
        ]


class ScopedKnowledgeService(KnowledgeService):
    def __init__(self, session, user, *, scope: RetrievalScope, **options):
        super().__init__(session, user, **options)
        self.scope = scope
        self.documents = _ScopedDocuments(session, scope)

    def search_scoped(self, query: str, *, top_k: int):
        device_id = self.scope.target_device_id
        if self.scope.mode == "device_scoped" and device_id is None:
            raise RetrievalError("设备检索缺少可信目标")
        hits = self.search_knowledge(query, device_id=device_id, top_k=top_k)
        model = self.documents.effective_model
        evidence = [
            (chunk, score) for chunk, score in hits
            if all(value.strip() for value in (chunk.document_id, chunk.document_version, chunk.chunk_id))
            and (model is None or chunk.applicable_model in (None, model))
            and (self.scope.include_general_docs or chunk.applicable_model is not None)
        ]
        return model, evidence
