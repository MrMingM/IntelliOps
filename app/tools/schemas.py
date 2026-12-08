"""模型可填写的工具参数与可直接传给 OpenAI Chat Completions 的定义。"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.services.ticket_service import NewTicket, TicketStatusFilter


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class SearchKnowledgeInput(ToolInput):
    query: str = Field(min_length=1, max_length=2000)
    device_id: str | None = Field(default=None, min_length=1, max_length=64)
    top_k: int = Field(default=3, ge=1, le=10)


class GetDeviceInput(ToolInput):
    device_id: str = Field(min_length=1, max_length=64)


class SearchTicketsInput(GetDeviceInput):
    status: TicketStatusFilter | None = None
    limit: int = Field(default=10, ge=1, le=100)


class CreateTicketInput(NewTicket):
    """建单参数与服务使用相同的约束。"""


def get_openai_tool_schemas() -> list[dict[str, Any]]:
    """每次返回独立的函数定义，方便调用方使用或调整。"""
    tools = (
        ("search_knowledge", "查询有权访问的维修规范并返回原文证据。", SearchKnowledgeInput),
        ("get_device", "查询指定设备的档案和状态。", GetDeviceInput),
        ("search_tickets", "查询指定设备的工单；ACTIVE 表示待处理和处理中。", SearchTicketsInput),
        ("create_ticket", "为指定设备创建一张待处理工单。", CreateTicketInput),
    )
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": schema.model_json_schema(),
            },
        }
        for name, description, schema in tools
    ]
