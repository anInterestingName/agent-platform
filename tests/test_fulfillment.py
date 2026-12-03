"""测试健康检查与 /internal/fulfillment 幂等履约契约（对齐 go-blade fulfillment.v1）。"""

from __future__ import annotations

import httpx
import pytest

from core.config import Settings
from tests.conftest import bridge_headers


@pytest.mark.asyncio
async def test_health_probes(client: httpx.AsyncClient) -> None:
    live = await client.get("/healthz/live")
    assert live.status_code == 200
    assert live.json()["status"] == "ok"

    ready = await client.get("/healthz/ready")
    assert ready.status_code == 200
    data = ready.json()
    assert data["status"] == "ready"
    assert "ecommerce_cs" in data["templates"]


@pytest.mark.asyncio
async def test_fulfillment_rejects_missing_or_invalid_hmac(client: httpx.AsyncClient) -> None:
    resp = await client.get("/internal/fulfillment/versions")
    assert resp.status_code == 401

    resp2 = await client.get(
        "/internal/fulfillment/versions",
        headers={"X-Blade-Tenant-Id": "000000", "X-Timestamp": "1", "X-Signature": "bad"},
    )
    assert resp2.status_code == 401


@pytest.mark.asyncio
async def test_fulfillment_versions_and_idempotent_delivery(
    client: httpx.AsyncClient, test_settings: Settings
) -> None:
    # 1. 查询当前可售版本（应仅包含 3 个 sales_enabled=True 版本）
    headers, _ = bridge_headers(test_settings)
    list_resp = await client.get("/internal/fulfillment/versions", headers=headers)
    assert list_resp.status_code == 200
    assert list_resp.json()["total"] == 3

    # 2. 履约开通托管专业版（月赠 50,000 点）
    payload = {
        "fulfillment_id": "ful_10001",
        "order_id": "ord_20001",
        "buyer_id": "9001",
        "version_id": "agent_hosted_pro_30d",
        "quantity": 1,
        "product_id": "prod_1",
    }
    h1, b1 = bridge_headers(test_settings, body_obj=payload)
    r1 = await client.post("/internal/fulfillment/submit", headers=h1, content=b1)
    assert r1.status_code == 200
    assert r1.json()["status"] == "DELIVERED"
    first_resource = r1.json()["resource_id"]

    # 3. 相同参数重投 -> 精确回放，不重复加点
    h2, b2 = bridge_headers(test_settings, body_obj=payload)
    r2 = await client.post("/internal/fulfillment/submit", headers=h2, content=b2)
    assert r2.status_code == 200
    assert r2.json()["resource_id"] == first_resource

    # 验证控制台查询余额仍为 50,000（未被重复发放，且符合统一信封）
    ws_resp = await client.get("/console/workspace/me", headers={"X-Dev-User-Id": "9001"})
    assert ws_resp.status_code == 200
    assert ws_resp.json()["success"] is True
    assert ws_resp.json()["data"]["credits"]["monthly_balance"] == 50000

    # 4. 相同 fulfillment_id 但数量被篡改 -> 409 Conflict（供 Go Bridge 映射 AlreadyExists）
    tampered = dict(payload, quantity=2)
    h3, b3 = bridge_headers(test_settings, body_obj=tampered)
    r3 = await client.post("/internal/fulfillment/submit", headers=h3, content=b3)
    assert r3.status_code == 409

    # 5. 追加购买点数加油包（quantity=2 -> 200,000 点）
    pack_payload = {
        "fulfillment_id": "ful_10002",
        "order_id": "ord_20002",
        "buyer_id": "9001",
        "version_id": "agent_credits_100k",
        "quantity": 2,
    }
    h4, b4 = bridge_headers(test_settings, body_obj=pack_payload)
    r4 = await client.post("/internal/fulfillment/submit", headers=h4, content=b4)
    assert r4.status_code == 200
    assert r4.json()["status"] == "DELIVERED"

    ws_resp2 = await client.get("/console/workspace/me", headers={"X-Dev-User-Id": "9001"})
    assert ws_resp2.json()["data"]["credits"]["pack_balance"] == 200000

    # 6. 已下架版本返回稳定 NOT_DELIVERED（供商城触发原路退积分）
    retired_payload = {
        "fulfillment_id": "ful_10003",
        "order_id": "ord_20003",
        "buyer_id": "9001",
        "version_id": "agent_retired_v1",
        "quantity": 1,
    }
    h5, b5 = bridge_headers(test_settings, body_obj=retired_payload)
    r5 = await client.post("/internal/fulfillment/submit", headers=h5, content=b5)
    assert r5.status_code == 200
    assert r5.json()["status"] == "NOT_DELIVERED"
    assert r5.json()["failure_code"] == "VERSION_DISABLED"

    # 7. 回查履约：本人可查，其他买家查返回 404
    hq, _ = bridge_headers(test_settings)
    q_ok = await client.get("/internal/fulfillment/ful_10001?buyer_id=9001", headers=hq)
    assert q_ok.status_code == 200
    assert q_ok.json()["status"] == "DELIVERED"

    q_other = await client.get("/internal/fulfillment/ful_10001?buyer_id=9999", headers=hq)
    assert q_other.status_code == 404
