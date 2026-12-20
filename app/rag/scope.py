"""由运行时策略确定的检索范围，与模型工具参数分开传递。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class RetrievalScope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["general", "device_scoped"]
    target_device_id: str | None = None
    target_model: str | None = None
    include_general_docs: bool = True
    source: str
