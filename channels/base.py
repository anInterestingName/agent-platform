"""统一渠道适配器契约（隔离 Open API、抖店飞鸽、未来淘宝/微信小店协议差异）。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from core.runtime.types import ChatInput, ChatResult


@dataclass(frozen=True)
class OutboundAction:
    """发回外部渠道的标准化动作。"""

    channel_type: str
    external_conv_id: str
    action_type: str  # send_reply / push_copilot_draft / transfer_human
    text: str
    metadata: dict[str, Any] = field(default_factory=dict)


class ChannelAdapter(ABC):
    """外部渠道适配器基类。"""

    channel_type: str

    @abstractmethod
    def parse_inbound(
        self,
        *,
        workspace_id: int,
        agent_id: int,
        payload: dict[str, Any],
        reply_mode: str = "auto",
    ) -> ChatInput:
        """将渠道原始消息解析为平台统一 ChatInput。"""

    @abstractmethod
    def format_outbound(self, result: ChatResult, external_conv_id: str) -> OutboundAction:
        """将平台 ChatResult 翻译为渠道发送/草稿/转人工动作。"""
