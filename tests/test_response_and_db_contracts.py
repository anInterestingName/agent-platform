"""测试分层请求/响应契约、软删除隔离、部分唯一索引复用与 500 内部异常脱敏。"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from apps.api.deps import InMemoryQueueAdapter
from apps.api.main import create_app
from core.config import Settings
from core.db.base import DatabaseManager
from core.db.models import Agent, ToolDefinition


@pytest.mark.asyncio
async def test_console_envelope_pagination_and_soft_delete_isolation(
    client: httpx.AsyncClient, db_manager: DatabaseManager
) -> None:
    dev_h = {"X-Dev-User-Id": "9101"}

    # 1. 创建两个 Agent 并校验统一信封与 X-Request-Id
    a1 = await client.post("/console/agents", headers=dev_h, json={"name": "客服一号"})
    assert a1.status_code == 200
    assert a1.headers.get("X-Request-Id")
    assert a1.json()["code"] == 200
    assert a1.json()["success"] is True
    agent1_id = int(a1.json()["data"]["id"])

    a2 = await client.post("/console/agents", headers=dev_h, json={"name": "客服二号"})
    assert a2.status_code == 200
    agent2_id = int(a2.json()["data"]["id"])

    # 2. 验证 IPage 分页结构
    page_r = await client.get("/console/agents?current=1&size=1", headers=dev_h)
    assert page_r.status_code == 200
    page_data = page_r.json()["data"]
    assert page_data["total"] == 2
    assert page_data["size"] == 1
    assert page_data["current"] == 1
    assert page_data["pages"] == 2
    assert len(page_data["records"]) == 1

    # 3. 签发 API Key 并逻辑删除 agent1 -> 列表中隐藏且 Open API 返回 404
    key = (
        await client.post(
            "/console/api-keys",
            headers=dev_h,
            json={"name": "k1", "allowed_agent_ids": [agent1_id, agent2_id]},
        )
    ).json()["data"]["api_key"]

    del_r = await client.delete(f"/console/agents/{agent1_id}", headers=dev_h)
    assert del_r.status_code == 200
    assert del_r.json()["data"]["deleted"] is True

    async with db_manager.session_factory() as db:
        row = await db.get(Agent, agent1_id)
        assert row is not None
        assert row.is_deleted == 1
        assert row.created_by == 9101
        assert row.updated_by == 9101

    page_after = await client.get("/console/agents?current=1&size=10", headers=dev_h)
    assert page_after.json()["data"]["total"] == 1
    assert page_after.json()["data"]["records"][0]["id"] == str(agent2_id)

    chat_deleted = await client.post(
        f"/v1/agents/{agent1_id}/chat",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "conversation_id": "conv_del",
            "end_user_id": "u_del",
            "message": {"text": "你好"},
        },
    )
    assert chat_deleted.status_code == 404
    assert chat_deleted.json()["error"]["code"] == "AGENT_NOT_FOUND"
    assert chat_deleted.json()["error"]["request_id"]


@pytest.mark.asyncio
async def test_partial_unique_index_allows_recreate_after_soft_delete(
    client: httpx.AsyncClient, db_manager: DatabaseManager
) -> None:
    dev_h = {"X-Dev-User-Id": "9102"}
    agent_id = int(
        (
            await client.post("/console/agents", headers=dev_h, json={"name": "工具测试Agent"})
        ).json()["data"]["id"]
    )
    t1 = await client.post(
        f"/console/agents/{agent_id}/tools",
        headers=dev_h,
        json={"name": "get_order", "endpoint_url": "https://a.internal/order"},
    )
    assert t1.status_code == 200
    t1_id = int(t1.json()["data"]["id"])

    # 软删除旧工具后，允许同 agent_id + name 重建（WHERE is_deleted = 0 部分唯一索引）
    async with db_manager.session_factory() as db:
        row = await db.get(ToolDefinition, t1_id)
        assert row is not None
        row.is_deleted = 1
        await db.commit()

    t2 = await client.post(
        f"/console/agents/{agent_id}/tools",
        headers=dev_h,
        json={"name": "get_order", "endpoint_url": "https://b.internal/order"},
    )
    assert t2.status_code == 200
    assert int(t2.json()["data"]["id"]) != t1_id

    async with db_manager.session_factory() as db:
        active = list(
            (
                await db.execute(
                    select(ToolDefinition).where(
                        ToolDefinition.agent_id == agent_id,
                        ToolDefinition.is_deleted == 0,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(active) == 1
        assert active[0].endpoint_url == "https://b.internal/order"


@pytest.mark.asyncio
async def test_open_api_error_envelope_batch_limit_and_500_sanitization(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    app = create_app(settings=test_settings, db_manager=db_manager, queue=memory_queue)

    @app.get("/v1/debug-crash")
    async def crash_v1() -> None:
        raise RuntimeError("secret-db-password-leak-check")

    @app.get("/console/debug-crash")
    async def crash_console() -> None:
        raise RuntimeError("secret-console-stack-leak-check")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as ac:
        # 1. Open API 未授权返回标准 {"error": ...} 且带 X-Request-Id
        unauth = await ac.post(
            "/v1/products/sync",
            json=[{"external_product_id": "p1", "title": "t1"}],
        )
        assert unauth.status_code == 401
        assert unauth.json()["error"]["code"] == "API_KEY_MISSING"
        assert unauth.json()["error"]["request_id"] == unauth.headers["X-Request-Id"]

        # 2. 超过单次 100 条批量上限返回 422 VALIDATION_ERROR
        dev_h = {"X-Dev-User-Id": "9103"}
        key = (
            await ac.post("/console/api-keys", headers=dev_h, json={"name": "batch-key"})
        ).json()["data"]["api_key"]
        too_many = [{"external_product_id": f"p_{i}", "title": f"商品{i}"} for i in range(101)]
        batch_r = await ac.post(
            "/v1/products/sync",
            headers={"Authorization": f"Bearer {key}"},
            json=too_many,
        )
        assert batch_r.status_code == 422
        assert batch_r.json()["error"]["code"] == "VALIDATION_ERROR"

        # 3. 控制台未登录返回 ConsoleResponse 失败信封
        c_unauth = await ac.get("/console/workspace/me")
        assert c_unauth.status_code == 401
        assert c_unauth.json()["success"] is False
        assert c_unauth.json()["code"] == 401

        # 4. 未捕获 500 内部异常绝不透出原始敏感信息
        r500_v1 = await ac.get("/v1/debug-crash")
        assert r500_v1.status_code == 500
        assert r500_v1.json()["error"]["code"] == "INTERNAL_ERROR"
        assert "secret-db-password" not in r500_v1.text

        r500_c = await ac.get("/console/debug-crash")
        assert r500_c.status_code == 500
        assert r500_c.json()["success"] is False
        assert "secret-console-stack" not in r500_c.text
