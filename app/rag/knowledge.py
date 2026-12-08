"""用当前用户可访问的维修文档构建内存索引。"""

from contextlib import closing
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import PROJECT_ROOT
from app.core.security import UserContext
from app.rag.chunking import Chunk, split_text
from app.rag.embedding import EmbeddingProvider, EmbeddingService
from app.rag.retrieval import BM25Retriever, FAISSVectorStore, rrf_fusion
from app.repositories.document_repo import DocumentRepository
from app.services.device_service import DeviceService


class RetrievalError(RuntimeError):
    """文件读取、向量生成或检索排序出错。"""


class KnowledgeService:
    def __init__(
        self,
        session: Session,
        user: UserContext,
        *,
        embedding_provider: EmbeddingProvider | None = None,
        project_root: Path = PROJECT_ROOT,
    ) -> None:
        self.user = user
        self.devices = DeviceService(session, user)
        self.documents = DocumentRepository(session)
        self.embedding_provider = embedding_provider
        self.project_root = project_root

    def search_knowledge(
        self, query: str, *, device_id: str | None = None, top_k: int = 3
    ) -> list[tuple[Chunk, float]]:
        device_model = self.devices.get_device(device_id).model if device_id is not None else None

        # SQL 查询返回的文档 ID 就是本次可索引的 ID，文件读取与排序都在此之后。
        allowed_documents = self.documents.list_accessible(self.user, device_model)

        try:
            docs_dir = (self.project_root / "data" / "docs").resolve()
            chunks = []
            for document in allowed_documents:
                path = (self.project_root / document.file_path).resolve()
                if not path.is_relative_to(docs_dir) or path.suffix.lower() != ".md":
                    raise ValueError("文档路径必须指向 data/docs 中的 Markdown 文件")
                chunks.extend(split_text(path.read_text(encoding="utf-8-sig"), document=document))
            if not chunks:
                return []

            texts = [query, *(chunk.content for chunk in chunks)]
            vectors = self._embed_texts(texts)
            if len(vectors) != len(texts):
                raise ValueError("向量数量与输入数量不匹配")
            query_vector, *chunk_vectors = vectors
            vector_store = FAISSVectorStore(len(query_vector))
            vector_store.add_chunks(chunks, chunk_vectors)
            vector_results = vector_store.search(query_vector, len(chunks))
            keyword_results = BM25Retriever(chunks).search(query, len(chunks))
            return rrf_fusion(vector_results, keyword_results, top_k=top_k)
        except Exception as exc:
            raise RetrievalError("知识检索失败") from exc

    def _embed_texts(self, texts: list[str]) -> list[list[float]]:
        if self.embedding_provider is not None:
            return self.embedding_provider.embed_texts(texts)
        with closing(EmbeddingService()) as provider:
            return provider.embed_texts(texts)
