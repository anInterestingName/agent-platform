"""对外可交付标准 Open API（/v1/*）请求与强类型响应 Schema。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class AttachmentIn(BaseModel):
    """对话消息结构化附件（商品卡片、订单卡片、图片等）。"""

    type: str
    product_id: str = ""
    order_id: str = ""
    url: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class MessageIn(BaseModel):
    """买家单轮输入消息。"""

    text: str = Field(..., min_length=1, max_length=4000)
    attachments: list[AttachmentIn] = Field(default_factory=list, max_length=10)


class ChatRequest(BaseModel):
    """Open API 标准对话请求体。"""

    conversation_id: str = Field(..., min_length=1, max_length=128)
    end_user_id: str = Field(..., min_length=1, max_length=128)
    stream: bool = False
    reply_mode: str = Field(default="auto", pattern="^(auto|copilot)$")
    message: MessageIn
    metadata: dict[str, Any] = Field(default_factory=dict)


class ProductSyncItem(BaseModel):
    """单条结构化商品增量同步项。"""

    external_product_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=256)
    skus: list[dict[str, Any]] = Field(default_factory=list)
    selling_points: str = ""
    policy_notes: str = ""


class KnowledgeChunkIn(BaseModel):
    """单条知识库分片写入项。"""

    kb_id: int = 1
    doc_id: int = 1
    content: str = Field(..., min_length=1, max_length=8000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class HandoffOut(BaseModel):
    """人工坐席转接状态与摘要。"""

    required: bool
    reason: str = ""
    summary: str = ""


class ToolCallLogOut(BaseModel):
    """单次外部业务工具调用结果摘要。"""

    name: str
    success: bool
    error: str = ""


class ChatResponse(BaseModel):
    """Open API 同步对话标准响应（64 位雪花 ID 统一为字符串）。"""

    conversation_id: str
    message_id: str
    trace_id: str
    reply: str
    delivery_action: str
    billing_mode: str
    credits_used: int
    emotion_state: str
    handoff: HandoffOut
    guardrail_hit: str = ""
    degraded_code: str = ""
    tool_calls: list[ToolCallLogOut] = Field(default_factory=list)


class ProductSyncResponse(BaseModel):
    """批量结构化商品同步结果。"""

    synced: int


class KnowledgeChunksResponse(BaseModel):
    """批量知识库分片写入结果。"""

    inserted: int


class OpenApiErrorDetail(BaseModel):
    """Open API 标准错误明细体。"""

    code: str
    message: str
    request_id: str


class OpenApiErrorResponse(BaseModel):
    """Open API 标准错误响应信封。"""

    error: OpenApiErrorDetail
