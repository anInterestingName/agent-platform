"""测试抖店飞鸽 Webhook 200ms 快速 ACK 去重与 ARQ Worker 异步消费（含 Copilot 模式）。"""

from __future__ import annotations

import json
import time

import httpx
import pytest

from agents.ecommerce_cs.graph import EcommerceCSAgentRunner
from apps.api.deps import InMemoryQueueAdapter
from apps.worker.tasks import process_douyin_feige_message
from core.billing.service import BillingService
from core.config import Settings
from core.db.base import DatabaseManager
from core.db.models import ChannelBinding
from core.guardrails.ecommerce import EcommerceGuardrail
from core.knowledge.retriever import KnowledgeRetriever
from core.model_gateway.gateway import ModelGateway
from core.security.crypto import SecretBox, sign_hmac_sha256
from core.tools.executor import WebhookToolExecutor
from tests.conftest import bridge_headers


@pytest.mark.asyncio
async def test_douyin_webhook_ack_dedup_and_worker_copilot_execution(
    client: httpx.AsyncClient,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
    test_settings: Settings,
) -> None:
    payload = {
        "shop_id": "dy_shop_888",
        "msg_id": "dy_msg_001",
        "pigeon_cid": "pigeon_conv_123",
        "buyer_open_id": "dy_buyer_open_9",
        "msg_type": "product_card",
        "content": "这件尺码偏大吗？",
        "card": {"product_id": "dy_prod_100"},
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ts = str(int(time.time()))
    sig = sign_hmac_sha256(test_settings.douyin_webhook_secret.get_secret_value(), ts, raw)

    # 1. 无效签名被拒绝
    bad = await client.post("/webhooks/douyin/feige", content=raw)
    assert bad.status_code == 401

    # 2. 首次合法回调 -> 200ms ACK 且成功入队
    headers = {
        "Content-Type": "application/json",
        "X-Douyin-Timestamp": ts,
        "X-Douyin-Signature": sig,
    }
    ok1 = await client.post("/webhooks/douyin/feige", headers=headers, content=raw)
    assert ok1.status_code == 200
    assert ok1.json()["enqueued"] is True
    assert len(memory_queue.enqueued) == 1

    # 3. 抖店重复推送相同 msg_id -> 幂等去重不重复入队
    ok2 = await client.post("/webhooks/douyin/feige", headers=headers, content=raw)
    assert ok2.status_code == 200
    assert ok2.json()["enqueued"] is False
    assert len(memory_queue.enqueued) == 1

    # 4. 绑定抖店店铺（Copilot 副驾驶模式）并运行 ARQ Worker 消费任务
    fh, fb = bridge_headers(
        test_settings,
        body_obj={
            "fulfillment_id": "ful_dy_1",
            "order_id": "ord_dy_1",
            "buyer_id": "8100",
            "version_id": "agent_hosted_pro_30d",
            "quantity": 1,
        },
    )
    assert (
        await client.post("/internal/fulfillment/submit", headers=fh, content=fb)
    ).status_code == 200

    dev_h = {"X-Dev-User-Id": "8100"}
    ws_id = int(
        (await client.get("/console/workspace/me", headers=dev_h)).json()["data"]["workspace_id"]
    )
    agent_id = int(
        (
            await client.post(
                "/console/agents",
                headers=dev_h,
                json={"name": "抖店旗舰客服", "billing_mode": "hosted"},
            )
        ).json()["data"]["id"]
    )
    async with db_manager.session_factory() as db:
        db.add(
            ChannelBinding(
                workspace_id=ws_id,
                agent_id=agent_id,
                channel_type="douyin_feige",
                external_shop_id="dy_shop_888",
                reply_mode="copilot",
                status=1,
            )
        )
        await db.commit()

    secret_box = SecretBox(test_settings.master_encryption_key.get_secret_value())
    worker_ctx = {
        "db_manager": db_manager,
        "cs_runner": EcommerceCSAgentRunner(
            billing=BillingService(),
            model_gateway=ModelGateway(test_settings, secret_box),
            retriever=KnowledgeRetriever(),
            tool_executor=WebhookToolExecutor(secret_box),
            guardrail=EcommerceGuardrail(),
        ),
    }
    task_name, task_payload = memory_queue.enqueued[0]
    assert task_name == "process_douyin_feige_message"
    res = await process_douyin_feige_message(worker_ctx, task_payload)
    assert res["status"] == "ok"
    assert res["action"] == "push_copilot_draft"
