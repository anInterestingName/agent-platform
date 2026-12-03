"""测试双模计费隔离（Hosted 月赠点优先扣减/零额降级 + BYOK AES-256-GCM 加密与订阅闸门）。"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from core.config import Settings
from core.db.base import DatabaseManager
from core.db.models import (
    ByokProviderKey,
    CreditAccount,
    CreditLedger,
    WorkspaceSubscription,
    utc_now,
)
from tests.conftest import bridge_headers


@pytest.mark.asyncio
async def test_hosted_billing_deducts_monthly_first_and_degrades_when_empty(
    client: httpx.AsyncClient,
    db_manager: DatabaseManager,
    test_settings: Settings,
) -> None:
    # 1. 创建商家 Workspace、托管 Agent 与 API Key
    dev_headers = {"X-Dev-User-Id": "7001"}
    ws = (await client.get("/console/workspace/me", headers=dev_headers)).json()["data"]
    ws_id = int(ws["workspace_id"])

    agent_resp = await client.post(
        "/console/agents",
        headers=dev_headers,
        json={"name": "托管电商客服", "billing_mode": "hosted", "model_name": "deepseek-chat"},
    )
    assert agent_resp.status_code == 200
    agent_id = int(agent_resp.json()["data"]["id"])

    key_resp = await client.post(
        "/console/api-keys",
        headers=dev_headers,
        json={"name": "shop-key", "allowed_agent_ids": [agent_id]},
    )
    api_key = key_resp.json()["data"]["api_key"]

    # 2. 初始 0 点数 -> 触发默认优雅降级转人工（不抛 500）
    chat0 = await client.post(
        f"/v1/agents/{agent_id}/chat",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "conversation_id": "conv_empty",
            "end_user_id": "u_1",
            "message": {"text": "这款衣服有货吗"},
        },
    )
    assert chat0.status_code == 200
    assert chat0.json()["degraded_code"] == "HOSTED_CREDITS_EXHAUSTED"
    assert chat0.json()["handoff"]["required"] is True
    assert chat0.json()["credits_used"] == 0

    # 3. 充值少量月赠点 (1 点) + 永久加油包 (100 点)，验证优先扣月赠再扣加油包
    async with db_manager.session_factory() as db:
        acct = await db.get(CreditAccount, ws_id)
        assert acct is not None
        acct.monthly_balance = 1
        acct.monthly_expires_at = utc_now() + timedelta(days=10)
        acct.pack_balance = 100
        await db.commit()

    chat1 = await client.post(
        f"/v1/agents/{agent_id}/chat",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "conversation_id": "conv_paid",
            "end_user_id": "u_1",
            "message": {"text": "请问你们默认发什么快递？"},
        },
    )
    assert chat1.status_code == 200
    used = chat1.json()["credits_used"]
    assert used >= 1
    assert chat1.json()["billing_mode"] == "hosted"

    async with db_manager.session_factory() as db:
        acct = await db.get(CreditAccount, ws_id)
        assert acct is not None
        assert acct.monthly_balance == 0
        assert acct.pack_balance == 100 - (used - 1)


@pytest.mark.asyncio
async def test_byok_encryption_subscription_gate_and_zero_platform_credits(
    client: httpx.AsyncClient,
    db_manager: DatabaseManager,
    test_settings: Settings,
) -> None:
    dev_headers = {"X-Dev-User-Id": "7002"}

    # 1. 保存 BYOK Key，校验掩码返回且数据库为加密密文（不含明文）
    raw_byok = "mock-sk-secret-customer-key-9988"
    k_resp = await client.post(
        "/console/byok-keys",
        headers=dev_headers,
        json={"provider": "deepseek", "api_key": raw_byok},
    )
    assert k_resp.status_code == 200
    byok_key_id = int(k_resp.json()["data"]["id"])
    assert k_resp.json()["data"]["key_masked"] == "moc****9988"
    assert raw_byok not in k_resp.text

    async with db_manager.session_factory() as db:
        row = await db.get(ByokProviderKey, byok_key_id)
        assert row is not None
        assert raw_byok.encode("utf-8") not in row.key_ciphertext

    # 2. 创建 BYOK Agent 与 API Key
    a_resp = await client.post(
        "/console/agents",
        headers=dev_headers,
        json={
            "name": "BYOK客服",
            "billing_mode": "byok",
            "byok_key_id": byok_key_id,
            "model_name": "deepseek-chat",
        },
    )
    agent_id = int(a_resp.json()["data"]["id"])
    api_key = (
        await client.post(
            "/console/api-keys",
            headers=dev_headers,
            json={"name": "byok-api", "allowed_agent_ids": [agent_id]},
        )
    ).json()["data"]["api_key"]

    # 3. 未购买 BYOK 订阅 -> 返回 402 标准开发者错误信封（绝不回退平台托管）
    r_blocked = await client.post(
        f"/v1/agents/{agent_id}/chat",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "conversation_id": "conv_byok",
            "end_user_id": "u_2",
            "message": {"text": "你好，请问什么时候发货"},
        },
    )
    assert r_blocked.status_code == 402
    assert r_blocked.json()["error"]["code"] == "BYOK_SUBSCRIPTION_EXPIRED"
    assert r_blocked.json()["error"]["request_id"]

    # 4. 通过商城履约开通 BYOK 专业版订阅
    ful_payload = {
        "fulfillment_id": "ful_byok_01",
        "order_id": "ord_byok_01",
        "buyer_id": "7002",
        "version_id": "agent_byok_pro_30d",
        "quantity": 1,
    }
    fh, fb = bridge_headers(test_settings, body_obj=ful_payload)
    f_resp = await client.post("/internal/fulfillment/submit", headers=fh, content=fb)
    assert f_resp.status_code == 200
    assert f_resp.json()["status"] == "DELIVERED"

    # 5. 再次对话成功，且平台扣点为 0 并记录 BYOK_AUDIT 流水
    r_ok = await client.post(
        f"/v1/agents/{agent_id}/chat",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "conversation_id": "conv_byok",
            "end_user_id": "u_2",
            "message": {"text": "你好，请问什么时候发货"},
        },
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["billing_mode"] == "byok"
    assert r_ok.json()["credits_used"] == 0

    async with db_manager.session_factory() as db:
        ledgers = list(
            (await db.execute(select(CreditLedger).where(CreditLedger.change_type == "BYOK_AUDIT")))
            .scalars()
            .all()
        )
        assert len(ledgers) == 1
        assert ledgers[0].delta_monthly == 0
        assert ledgers[0].delta_pack == 0
        subs = list((await db.execute(select(WorkspaceSubscription))).scalars().all())
        assert len(subs) == 1
