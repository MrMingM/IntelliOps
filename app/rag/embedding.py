"""线上向量提供方及其测试可替换接口。"""

from typing import Protocol

from openai import OpenAI

from app.core.config import Settings, get_settings

_BATCH_SIZE = 64


class EmbeddingProvider(Protocol):
    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


class EmbeddingService:
    def __init__(self, settings: Settings | None = None) -> None:
        settings = settings or get_settings()
        if not settings.embedding_api_key or not settings.embedding_model:
            raise ValueError("请配置 EMBEDDING_API_KEY 和 EMBEDDING_MODEL")
        self.model = settings.embedding_model
        self.client = OpenAI(
            api_key=settings.embedding_api_key,
            base_url=settings.embedding_base_url or "https://api.openai.com/v1",
            timeout=settings.llm_timeout,
            max_retries=settings.llm_max_retries,
        )

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        embeddings: list[list[float]] = []
        for start in range(0, len(texts), _BATCH_SIZE):
            batch = texts[start:start + _BATCH_SIZE]
            response = self.client.embeddings.create(model=self.model, input=batch)
            ordered = sorted(response.data, key=lambda item: item.index)
            if [item.index for item in ordered] != list(range(len(batch))):
                raise ValueError("向量服务返回的输入编号不完整或重复")
            embeddings.extend(item.embedding for item in ordered)
        return embeddings

    def close(self) -> None:
        self.client.close()
