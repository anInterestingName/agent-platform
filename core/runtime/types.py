"""Agent 运行时标准输入、输出与 SSE 事件契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Attachment:
    """结构化消息附件（商品卡片、订单卡片、图片等）。"""

    type: str  # product_card / order_card / image
    product_id: str = ""
    order_id: str = ""
    url: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "product_id": self.product_id,
            "order_id": self.order_id,
            "url": self.url,
            "extra": self.extra,
        }


@dataclass(frozen=True)
class ChatInput:
    """屏蔽渠道差异后的统一 Agent 执行入参。"""

    workspace_id: int
    agent_id: int
    channel_type: str
    external_conv_id: str
    end_user_id: str
    text: str
    external_msg_id: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    reply_mode: str = "auto"  # auto / copilot / night_auto


@dataclass(frozen=True)
class StreamEvent:
    """对外 SSE 流式事件契约（status / tool_call / delta / suggestion / handoff / done）。"""

    event: str
    data: dict[str, Any]


@dataclass(frozen=True)
class ChatResult:
    """统一 Agent 执行结果。"""

    conversation_id: int
    message_id: int
    trace_id: str
    reply_text: str
    delivery_action: str  # send / suggestion / handoff
    billing_mode: str
    credits_used: int
    emotion_state: str
    handoff_required: bool = False
    handoff_reason: str = ""
    handoff_summary: str = ""
    guardrail_hit: str = ""
    degraded_code: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
