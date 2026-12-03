"""电商平台回调 Webhook（/webhooks/*）请求校验与 ACK 响应 Schema。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DouyinWebhookPayload(BaseModel):
    """抖店飞鸽 Webhook 回调载荷（放行未知扩展字段以兼容平台迭代）。"""

    model_config = ConfigDict(extra="allow")

    shop_id: str = Field(..., min_length=1, max_length=128)
    msg_id: str = Field(..., min_length=1, max_length=128)
    pigeon_cid: str = ""
    conversation_id: str = ""
    buyer_open_id: str = ""
    buyer_id: str = ""
    msg_type: str = "text"
    content: str = ""
    card: dict[str, Any] = Field(default_factory=dict)
    image_url: str = ""

    @field_validator("shop_id", "msg_id", mode="before")
    @classmethod
    def _coerce_non_empty_id(cls, value: Any) -> str:
        """兼容平台可能推送的整型或字符串标识，并拒绝空白值。"""
        if value is None or isinstance(value, bool):
            raise ValueError("标识不能为空")
        if isinstance(value, (int, str)):
            normalized = str(value).strip()
            if normalized:
                return normalized
        raise ValueError("标识必须为非空字符串或整数")


class DouyinWebhookAckOut(BaseModel):
    """抖店飞鸽 Webhook 200ms 快速 ACK 响应。"""

    code: int = 0
    msg: str = "success"
    enqueued: bool
