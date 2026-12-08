"""应用配置：从环境变量 / .env 读取，不含任何默认密钥。"""

import math
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")

_SQLITE_RELATIVE_PREFIX = "sqlite:///./"


def _normalize_database_url(url: str) -> str:
    """把 sqlite:///./x.db 解析为项目根目录下的绝对路径，避免依赖启动时的工作目录。"""
    if url.startswith(_SQLITE_RELATIVE_PREFIX):
        relative = url[len(_SQLITE_RELATIVE_PREFIX):]
        return f"sqlite:///{(PROJECT_ROOT / relative).as_posix()}"
    return url


def _get_float(name: str, default: str) -> float:
    raw = os.getenv(name, default)
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是数字，当前值：{raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} 必须是大于 0 的有限数字")
    return value


def _get_int(name: str, default: str, minimum: int = 0) -> int:
    raw = os.getenv(name, default)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是整数，当前值：{raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} 不能小于 {minimum}")
    return value


@dataclass(frozen=True)
class Settings:
    database_url: str
    db_echo: bool
    llm_api_key: str = field(repr=False)
    llm_base_url: str
    llm_model: str
    llm_timeout: float
    llm_max_retries: int
    # Embedding 独立配置，故意不回退到 LLM_*
    embedding_api_key: str = field(repr=False)
    embedding_base_url: str
    embedding_model: str
    log_level: str


@lru_cache
def get_settings() -> Settings:
    return Settings(
        database_url=_normalize_database_url(
            os.getenv("DATABASE_URL", "sqlite:///./data/intelliops.db").strip()
        ),
        db_echo=os.getenv("DB_ECHO", "false").strip().lower() in {"1", "true", "yes"},
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        llm_base_url=os.getenv("LLM_BASE_URL", "").strip(),
        llm_model=os.getenv("LLM_MODEL", "").strip(),
        llm_timeout=_get_float("LLM_TIMEOUT", "30.0"),
        llm_max_retries=_get_int("LLM_MAX_RETRIES", "2"),
        embedding_api_key=os.getenv("EMBEDDING_API_KEY", "").strip(),
        embedding_base_url=os.getenv("EMBEDDING_BASE_URL", "").strip(),
        embedding_model=os.getenv("EMBEDDING_MODEL", "").strip(),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
    )
