"""抖店飞鸽渠道适配器骨架（Phase 3 完整联调开放平台 OAuth、卡片与回复接口）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from channels.base import ChannelAdapter, OutboundAction
from core.runtime.types import Attachment, ChatInput, ChatResult
from core.security.crypto import verify_hmac_sha256


class DouyinFeigeAdapter(ChannelAdapter):
    """抖店飞鸽消息解析、卡片提取、Webhook 验签与回复模式路由适配器。"""

    channel_type = "douyin_feige"

    def verify_webhook(
        self,
        *,
        secret: str,
        timestamp: str,
        signature: str,
        raw_body: bytes,
    ) -> bool:
        """校验抖店回调请求签名（Phase 3 对接正式抖店签名规范时可按官方头字段扩展）。"""
        return verify_hmac_sha256(secret, timestamp, signature, raw_body)

    def parse_inbound(
        self,
        *,
        workspace_id: int,
        agent_id: int,
        payload: dict[str, Any],
        reply_mode: str = "copilot",
    ) -> ChatInput:
        attachments: list[Attachment] = []
        msg_type = str(payload.get("msg_type", "text"))
        card = payload.get("card") or {}
        if msg_type == "product_card" or card.get("product_id"):
            attachments.append(
                Attachment(type="product_card", product_id=str(card.get("product_id", "")))
            )
        if msg_type == "order_card" or card.get("order_id"):
            attachments.append(
                Attachment(type="order_card", order_id=str(card.get("order_id", "")))
            )
        if msg_type == "image" or payload.get("image_url"):
            attachments.append(Attachment(type="image", url=str(payload.get("image_url", ""))))

        effective_mode = self._resolve_reply_mode(reply_mode)
        return ChatInput(
            workspace_id=workspace_id,
            agent_id=agent_id,
            channel_type=self.channel_type,
            external_conv_id=str(payload.get("conversation_id") or payload.get("pigeon_cid", "")),
            end_user_id=str(payload.get("buyer_open_id") or payload.get("buyer_id", "")),
            text=str(payload.get("content", "")),
            external_msg_id=str(payload.get("msg_id", "")),
            attachments=attachments,
            metadata={"shop_id": str(payload.get("shop_id", ""))},
            reply_mode=effective_mode,
        )

    def format_outbound(self, result: ChatResult, external_conv_id: str) -> OutboundAction:
        if result.handoff_required:
            return OutboundAction(
                channel_type=self.channel_type,
                external_conv_id=external_conv_id,
                action_type="transfer_human",
                text=result.reply_text,
                metadata={
                    "handoff_reason": result.handoff_reason,
                    "handoff_summary": result.handoff_summary,
                },
            )
        if result.delivery_action == "suggestion":
            return OutboundAction(
                channel_type=self.channel_type,
                external_conv_id=external_conv_id,
                action_type="push_copilot_draft",
                text=result.reply_text,
                metadata={"trace_id": result.trace_id},
            )
        return OutboundAction(
            channel_type=self.channel_type,
            external_conv_id=external_conv_id,
            action_type="send_reply",
            text=result.reply_text,
            metadata={"trace_id": result.trace_id},
        )

    @staticmethod
    def _resolve_reply_mode(configured_mode: str, now: datetime | None = None) -> str:
        """支持 night_auto：夜间（22:00-08:00）全自动接待，白天切副驾驶草稿模式。"""
        if configured_mode != "night_auto":
            return configured_mode
        hour = (now or datetime.now()).hour
        return "auto" if (hour >= 22 or hour < 8) else "copilot"
