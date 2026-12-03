"""抖店飞鸽 Webhook 快速接入入口（验签 + 幂等去重 + 200ms ACK 落异步队列）。"""

from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, Header, Request
from pydantic import ValidationError

from apps.api.deps import ContainerDep
from apps.api.schemas.webhooks import DouyinWebhookAckOut, DouyinWebhookPayload
from channels.douyin_feige import DouyinFeigeAdapter
from core.errors import AppError, ErrorCode

router = APIRouter(
    prefix="/webhooks/douyin",
    tags=["webhooks-douyin"],
    include_in_schema=False,
)
_douyin_adapter = DouyinFeigeAdapter()


@router.post("/feige", response_model=DouyinWebhookAckOut)
async def douyin_feige_webhook(
    request: Request,
    container: ContainerDep,
    x_douyin_timestamp: Annotated[str | None, Header()] = None,
    x_douyin_signature: Annotated[str | None, Header()] = None,
) -> DouyinWebhookAckOut:
    """接收抖店飞鸽消息推送：仅做验签、结构校验、去重与入队，确保 200ms 内快速 ACK 保响应率。"""
    raw_body = await request.body()
    ok = _douyin_adapter.verify_webhook(
        secret=container.settings.douyin_webhook_secret.get_secret_value(),
        timestamp=x_douyin_timestamp or "",
        signature=x_douyin_signature or "",
        raw_body=raw_body,
    )
    if not ok:
        raise AppError(ErrorCode.SIGNATURE_INVALID, "抖店 Webhook 签名校验失败", http_status=401)

    try:
        raw_payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise AppError(ErrorCode.INVALID_ARGUMENT, "无效 JSON 载荷", http_status=400) from exc

    if not isinstance(raw_payload, dict):
        raise AppError(ErrorCode.INVALID_ARGUMENT, "无效 JSON 载荷", http_status=400)

    try:
        validated = DouyinWebhookPayload.model_validate(raw_payload)
    except ValidationError as exc:
        raise AppError(
            ErrorCode.INVALID_ARGUMENT, "缺少 shop_id 或 msg_id", http_status=400
        ) from exc

    enqueued = await container.queue.dedup_and_enqueue(
        dedup_key=f"douyin:{validated.shop_id}:{validated.msg_id}",
        task_name="process_douyin_feige_message",
        payload=validated.model_dump(exclude_unset=True),
        ttl_seconds=3600,
    )
    return DouyinWebhookAckOut(code=0, msg="success", enqueued=enqueued)
