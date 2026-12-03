"""标准 Open API 与 Web 挂件渠道适配器。"""

from __future__ import annotations

from typing import Any

from channels.base import ChannelAdapter, OutboundAction
from core.runtime.types import Attachment, ChatInput, ChatResult


class OpenAPIChannelAdapter(ChannelAdapter):
    """对外交付 Open API 与 Web 挂件适配器。"""

    channel_type = "openapi"

    def parse_inbound(
        self,
        *,
        workspace_id: int,
        agent_id: int,
        payload: dict[str, Any],
        reply_mode: str = "auto",
    ) -> ChatInput:
        msg = payload.get("message") or {}
        raw_atts = msg.get("attachments") or []
        attachments = [
            Attachment(
                type=str(a.get("type", "unknown")),
                product_id=str(a.get("product_id", "")),
                order_id=str(a.get("order_id", "")),
                url=str(a.get("url", "")),
                extra=dict(a.get("extra") or {}),
            )
            for a in raw_atts
        ]
        return ChatInput(
            workspace_id=workspace_id,
            agent_id=agent_id,
            channel_type=self.channel_type,
            external_conv_id=str(payload["conversation_id"]),
            end_user_id=str(payload["end_user_id"]),
            text=str(msg.get("text", "")),
            external_msg_id=str(payload.get("message_id", "")),
            attachments=attachments,
            metadata=dict(payload.get("metadata") or {}),
            reply_mode=reply_mode,
        )

    def format_outbound(self, result: ChatResult, external_conv_id: str) -> OutboundAction:
        action = (
            "transfer_human"
            if result.handoff_required
            else ("push_copilot_draft" if result.delivery_action == "suggestion" else "send_reply")
        )
        return OutboundAction(
            channel_type=self.channel_type,
            external_conv_id=external_conv_id,
            action_type=action,
            text=result.reply_text,
            metadata={
                "trace_id": result.trace_id,
                "handoff_summary": result.handoff_summary,
                "credits_used": result.credits_used,
            },
        )
