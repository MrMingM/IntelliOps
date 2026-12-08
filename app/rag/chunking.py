"""按中文句界切分维修文档，并保留原文来源。"""

import re
from dataclasses import dataclass

from app.models.document import Document

_BOUNDARIES = (
    re.compile(r"\n+"),
    re.compile(r"[。！？!?；;]+"),
    re.compile(r"[ \t]+"),
)


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    document_id: str
    document_title: str
    page_number: int
    content: str
    document_version: str
    applicable_model: str | None
    store_id: str | None
    allowed_role: str


def _last_boundary(text: str, start: int, limit: int) -> int | None:
    for pattern in _BOUNDARIES:
        matches = list(pattern.finditer(text, start, limit))
        if matches:
            return matches[-1].end()
    return None


def split_text(
    text: str,
    *,
    document: Document,
    page_number: int = 1,
    chunk_size: int = 400,
    chunk_overlap: int = 32,
) -> list[Chunk]:
    """在字符上限内优先于换行、句末和空白处切开。"""
    if not 0 <= chunk_overlap < chunk_size:
        raise ValueError("切分重叠长度必须小于每块长度，且不能为负")

    text = text.strip()
    chunks: list[Chunk] = []
    start = 0
    while start < len(text):
        limit = min(start + chunk_size, len(text))
        end = limit
        if limit < len(text):
            end = _last_boundary(text, start, limit) or limit
        content = text[start:end].strip()
        if content:
            chunks.append(
                Chunk(
                    chunk_id=f"{document.id}_page_{page_number:03d}_chunk_{len(chunks) + 1:03d}",
                    document_id=document.id,
                    document_title=document.title,
                    page_number=page_number,
                    content=content,
                    document_version=document.version,
                    applicable_model=document.device_model,
                    store_id=document.store_id,
                    allowed_role=document.allowed_role,
                )
            )
        if end == len(text):
            break
        next_start = end - chunk_overlap
        if next_start <= start:
            start = end
        else:
            start = _last_boundary(text, next_start, end) or next_start
    return chunks
