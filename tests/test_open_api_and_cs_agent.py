"""测试 Open API 交付（同步/SSE 流式）、商品/知识检索、电商护栏、情绪升级与 Webhook 工具防越权。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import select

from apps.api.deps import InMemoryQueueAdapter
from apps.api.main import create_app
from core.config import Settings
from core.db.base import DatabaseManager
from core.db.models import Agent, GuardrailEvent
from core.model_gateway.gateway import ModelCompletionResult, ModelGateway
from core.security.crypto import SecretBox, verify_hmac_sha256
from core.tools.executor import WebhookToolExecutor
from tests.conftest import bridge_headers


class StubModelGateway(ModelGateway):
    """可编程回复内容的测试模型网关，用于精确验证输出护栏拦截。"""

    def __init__(self, settings: Settings, secret_box: SecretBox, scripted_reply: str) -> None:
        super().__init__(settings, secret_box)
        self._scripted_reply = scripted_reply

    async def complete(
        self,
        db: Any,
        *,
        agent: Agent,
        messages: list[dict[str, str]],
        timeout_seconds: float | None = None,
    ) -> ModelCompletionResult:
        return ModelCompletionResult(
            content=self._scripted_reply,
            model_name=agent.model_name,
            prompt_tokens=60,
            completion_tokens=40,
            credits_cost=2,
            provider_mode="mock",
        )


async def _bootstrap_hosted_agent(
    client: httpx.AsyncClient, settings: Settings, user_id: str = "8001"
) -> tuple[int, str]:
    fh, fb = bridge_headers(
        settings,
        body_obj={
            "fulfillment_id": f"ful_boot_{user_id}",
            "order_id": f"ord_boot_{user_id}",
            "buyer_id": user_id,
            "version_id": "agent_hosted_pro_30d",
            "quantity": 1,
        },
    )
    assert (
        await client.post("/internal/fulfillment/submit", headers=fh, content=fb)
    ).status_code == 200

    dev_h = {"X-Dev-User-Id": user_id}
    agent_id = int(
        (
            await client.post(
                "/console/agents",
                headers=dev_h,
                json={"name": "旗舰店客服", "billing_mode": "hosted"},
            )
        ).json()["data"]["id"]
    )
    api_key = (
        await client.post(
            "/console/api-keys",
            headers=dev_h,
            json={"name": "prod-key", "allowed_agent_ids": [agent_id]},
        )
    ).json()["data"]["api_key"]
    return agent_id, api_key


@pytest.mark.asyncio
async def test_open_api_product_sync_sse_and_emotion_handoff(
    client: httpx.AsyncClient, test_settings: Settings
) -> None:
    agent_id, api_key = await _bootstrap_hosted_agent(client, test_settings, "8001")
    auth_h = {"Authorization": f"Bearer {api_key}"}

    # 1. 同步结构化商品与政策知识
    sync_r = await client.post(
        "/v1/products/sync",
        headers=auth_h,
        json=[
            {
                "external_product_id": "sku_vip_01",
                "title": "极速月度会员套餐",
                "skus": [{"name": "30天标准版", "price": 29.9, "stock": 999}],
                "selling_points": "下单后自动开通，支持多端使用",
                "policy_notes": "开通后 7 天内未消耗流量可联系人工核实",
            }
        ],
    )
    assert sync_r.status_code == 200
    assert sync_r.json()["synced"] == 1

    kb_r = await client.post(
        "/v1/knowledge/chunks",
        headers=auth_h,
        json=[{"content": "默认下单后 2 分钟内自动发卡开通，可在我的订单页面查看状态。"}],
    )
    assert kb_r.status_code == 200

    # 2. 带商品卡片发起 SSE 流式对话
    sse_r = await client.post(
        f"/v1/agents/{agent_id}/chat",
        headers=auth_h,
        json={
            "conversation_id": "conv_sse_1",
            "end_user_id": "buyer_88",
            "stream": True,
            "message": {
                "text": "这个套餐下单后多久自动开通？",
                "attachments": [{"type": "product_card", "product_id": "sku_vip_01"}],
            },
        },
    )
    assert sse_r.status_code == 200
    body = sse_r.text
    assert "event: status" in body
    assert "event: delta" in body
    assert "event: done" in body
    assert "极速月度会员套餐" in body

    # 3. 连续 2 轮负面情绪 -> 第 2 轮触发自动转人工
    r_neg1 = await client.post(
        f"/v1/agents/{agent_id}/chat",
        headers=auth_h,
        json={
            "conversation_id": "conv_emo_1",
            "end_user_id": "buyer_89",
            "message": {"text": "怎么还没发货，太慢了"},
        },
    )
    assert r_neg1.status_code == 200
    assert r_neg1.json()["handoff"]["required"] is False
    assert r_neg1.json()["emotion_state"] == "frustrated"

    r_neg2 = await client.post(
        f"/v1/agents/{agent_id}/chat",
        headers=auth_h,
        json={
            "conversation_id": "conv_emo_1",
            "end_user_id": "buyer_89",
            "message": {"text": "真无语，敷衍人呢"},
        },
    )
    assert r_neg2.status_code == 200
    assert r_neg2.json()["handoff"]["required"] is True
    assert r_neg2.json()["delivery_action"] == "handoff"

    # 4. 高危投诉关键词 (12315) 首轮立即熔断转人工
    r_high = await client.post(
        f"/v1/agents/{agent_id}/chat",
        headers=auth_h,
        json={
            "conversation_id": "conv_high_1",
            "end_user_id": "buyer_90",
            "message": {"text": "你们再不解决我就直接打12315投诉"},
        },
    )
    assert r_high.status_code == 200
    assert r_high.json()["handoff"]["required"] is True
    assert r_high.json()["credits_used"] == 0


@pytest.mark.asyncio
async def test_output_guardrail_blocks_diversion_and_unauthorized_promise(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    secret_box = SecretBox(test_settings.master_encryption_key.get_secret_value())

    # 场景 A：模型试图导流加微信 -> 被拦截并安全改写
    app_div = create_app(
        settings=test_settings,
        db_manager=db_manager,
        queue=memory_queue,
        model_gateway=StubModelGateway(
            test_settings, secret_box, "亲，麻烦加微信 vx123456 我私下给您处理哦"
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_div), base_url="http://testserver"
    ) as ac:
        agent_id, api_key = await _bootstrap_hosted_agent(ac, test_settings, "8010")
        resp = await ac.post(
            f"/v1/agents/{agent_id}/chat",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "conversation_id": "conv_guard_1",
                "end_user_id": "buyer_g1",
                "message": {"text": "怎么联系售后？"},
            },
        )
        assert resp.status_code == 200
        assert resp.json()["guardrail_hit"] == "PLATFORM_DIVERSION_BLOCKED"
        assert "微信" not in resp.json()["reply"]

    # 场景 B：模型擅自承诺“直接给你免单” -> 被拦截并强制转人工
    app_prom = create_app(
        settings=test_settings,
        db_manager=db_manager,
        queue=memory_queue,
        model_gateway=StubModelGateway(test_settings, secret_box, "没问题，这次直接给你免单处理！"),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_prom), base_url="http://testserver"
    ) as ac:
        resp2 = await ac.post(
            f"/v1/agents/{agent_id}/chat",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "conversation_id": "conv_guard_2",
                "end_user_id": "buyer_g2",
                "message": {"text": "能免单吗？"},
            },
        )
        assert resp2.status_code == 200
        assert resp2.json()["guardrail_hit"] == "UNAUTHORIZED_PROMISE_BLOCKED"
        assert resp2.json()["handoff"]["required"] is True
        assert "免单" not in resp2.json()["reply"]

    async with db_manager.session_factory() as db:
        events = list((await db.execute(select(GuardrailEvent))).scalars().all())
        codes = {e.rule_code for e in events}
        assert "PLATFORM_DIVERSION_BLOCKED" in codes
        assert "UNAUTHORIZED_PROMISE_BLOCKED" in codes


@pytest.mark.asyncio
async def test_webhook_tool_injects_verified_end_user_id_and_hmac(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    captured: dict[str, Any] = {}
    tool_secret = "shop-webhook-secret-xyz"

    def mock_handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["body"] = request.content
        return httpx.Response(
            200, json={"order_id": "ord_777", "status": "已发货", "carrier": "顺丰"}
        )

    async def fake_public_resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))
    secret_box = SecretBox(test_settings.master_encryption_key.get_secret_value())
    tool_exec = WebhookToolExecutor(
        secret_box, http_client=mock_http, dns_resolver=fake_public_resolver
    )

    app = create_app(
        settings=test_settings,
        db_manager=db_manager,
        queue=memory_queue,
        tool_executor=tool_exec,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        agent_id, api_key = await _bootstrap_hosted_agent(ac, test_settings, "8020")
        reg = await ac.post(
            f"/console/agents/{agent_id}/tools",
            headers={"X-Dev-User-Id": "8020"},
            json={
                "name": "query_order",
                "description": "查询买家订单状态",
                "endpoint_url": "https://shop.internal/api/query-order",
                "signing_secret": tool_secret,
            },
        )
        assert reg.status_code == 200

        chat = await ac.post(
            f"/v1/agents/{agent_id}/chat",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "conversation_id": "conv_tool_1",
                "end_user_id": "verified_buyer_555",
                "message": {
                    "text": "帮我查一下我的订单物流",
                    "attachments": [{"type": "order_card", "order_id": "ord_777"}],
                },
            },
        )
        assert chat.status_code == 200
        assert chat.json()["tool_calls"][0]["name"] == "query_order"
        assert chat.json()["tool_calls"][0]["success"] is True
        assert "顺丰" in chat.json()["reply"]

    await mock_http.aclose()

    # 验证外发请求头强注入 verified_buyer_555 且 HMAC-SHA256 签名合法
    hdrs = {k.lower(): v for k, v in captured["headers"].items()}
    assert hdrs["x-end-user-id"] == "verified_buyer_555"
    assert verify_hmac_sha256(
        tool_secret,
        hdrs["x-agent-timestamp"],
        hdrs["x-agent-signature"],
        captured["body"],
        extra="verified_buyer_555",
    )
