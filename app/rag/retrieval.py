"""向量相似度、中文关键词排序与排名融合。"""

import unicodedata
from collections.abc import Sequence

import faiss
import jieba
import numpy as np
from rank_bm25 import BM25Okapi

from app.rag.chunking import Chunk

_STOP_WORDS = frozenset(
    {
        "的", "了", "是", "在", "和", "与", "及", "或", "而", "但", "也",
        "都", "就", "将", "被", "对", "中", "上", "下", "请问", "什么",
        "如何", "怎么", "怎样", "哪些", "有哪些", "为什么", "是否", "可以",
        "吗", "呢", "啊",
    }
)


def tokenize_zh(text: str, tokenizer: jieba.Tokenizer | None = None) -> list[str]:
    """切分中文词语，去除标点、空白和常见停用词。"""
    tokenizer = tokenizer if tokenizer is not None else jieba.Tokenizer()
    return [
        token.casefold()
        for token in tokenizer.cut(text)
        if token.strip()
        and token not in _STOP_WORDS
        and not all(
            unicodedata.category(char).startswith(("P", "Z", "S"))
            for char in token
        )
    ]


class BM25Retriever:
    def __init__(self, chunks: Sequence[Chunk]) -> None:
        self.chunks = list(chunks)
        self.tokenizer = jieba.Tokenizer()
        corpus = [tokenize_zh(chunk.content, self.tokenizer) for chunk in self.chunks]
        self.index = BM25Okapi(corpus) if any(corpus) else None

    def search(self, query: str, top_k: int) -> list[tuple[Chunk, float]]:
        if top_k < 0:
            raise ValueError("top_k 不能小于 0")
        if not top_k or self.index is None:
            return []

        query_tokens = tokenize_zh(query, self.tokenizer)
        if not query_tokens:
            return []
        scores = self.index.get_scores(query_tokens)
        ranked_indices = sorted(range(len(self.chunks)), key=scores.__getitem__, reverse=True)
        return [
            (self.chunks[index], float(scores[index]))
            for index in ranked_indices
            if scores[index] > 0
        ][:top_k]


class FAISSVectorStore:
    """把向量归一化后使用内积索引计算余弦相似度。"""

    def __init__(self, dim: int) -> None:
        if dim <= 0:
            raise ValueError("向量维度必须大于 0")
        self.index = faiss.IndexFlatIP(dim)
        self.chunks: list[Chunk] = []

    def add_chunks(self, chunks: list[Chunk], embeddings: list[list[float]]) -> None:
        if len(chunks) != len(embeddings):
            raise ValueError("文本块数量与向量数量不匹配")
        if not chunks:
            return
        matrix = np.array(embeddings, dtype=np.float32, order="C", copy=True)
        if matrix.shape != (len(chunks), self.index.d) or not np.isfinite(matrix).all():
            raise ValueError("文本块向量格式无效")
        faiss.normalize_L2(matrix)
        self.index.add(matrix)
        self.chunks.extend(chunks)

    def search(self, query_embedding: list[float], top_k: int) -> list[tuple[Chunk, float]]:
        if top_k < 0:
            raise ValueError("top_k 不能小于 0")
        if not top_k or not self.chunks:
            return []

        query = np.array([query_embedding], dtype=np.float32, order="C", copy=True)
        if query.shape != (1, self.index.d) or not np.isfinite(query).all():
            raise ValueError("查询向量格式无效")
        faiss.normalize_L2(query)
        scores, indices = self.index.search(query, min(top_k, len(self.chunks)))
        return [
            (self.chunks[int(index)], float(score))
            for score, index in zip(scores[0], indices[0])
            if index >= 0
        ]


def rrf_fusion(
    faiss_results: Sequence[tuple[Chunk, float]],
    bm25_results: Sequence[tuple[Chunk, float]],
    *,
    top_k: int,
    k: int = 60,
) -> list[tuple[Chunk, float]]:
    """使用各路排名的倒数加权，同一文本块在每路最多计分一次。"""
    if k <= 0 or top_k < 0:
        raise ValueError("融合要求 k > 0 且 top_k >= 0")
    fused_scores: dict[str, float] = {}
    chunks_by_id: dict[str, Chunk] = {}
    for results, discard_nonpositive in ((faiss_results, False), (bm25_results, True)):
        seen: set[str] = set()
        rank = 0
        for chunk, score in results:
            if (discard_nonpositive and score <= 0) or chunk.chunk_id in seen:
                continue
            seen.add(chunk.chunk_id)
            rank += 1
            chunks_by_id.setdefault(chunk.chunk_id, chunk)
            fused_scores[chunk.chunk_id] = fused_scores.get(chunk.chunk_id, 0.0) + 1 / (k + rank)

    ranked_ids = sorted(fused_scores, key=fused_scores.__getitem__, reverse=True)
    return [(chunks_by_id[chunk_id], fused_scores[chunk_id]) for chunk_id in ranked_ids[:top_k]]
