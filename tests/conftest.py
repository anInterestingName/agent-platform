"""Pytest 异步测试夹具（基于内存 SQLite + 内存队列 + Mock 模型，零外部依赖）。"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr

from apps.api.deps import InMemoryQueueAdapter
from apps.api.main import create_app
from core.config import Settings
from core.db.base import Base, DatabaseManager
from core.db.models import EntitlementVersion
from core.security.crypto import sign_hmac_sha256


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        app_env="test",
        app_debug=True,
        database_url="sqlite+aiosqlite:///:memory:",
        master_encryption_key=SecretStr("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="),
        fulfillment_bridge_secret=SecretStr("test-bridge-secret"),
        douyin_webhook_secret=SecretStr("test-douyin-secret"),
        oidc_dev_bypass=True,
        hosted_llm_api_key=SecretStr(""),
    )


@pytest_asyncio.fixture
async def db_manager(test_settings: Settings) -> AsyncIterator[DatabaseManager]:
    mgr = DatabaseManager(test_settings.database_url, echo=False)
    async with mgr.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # 预置 3 种首期商城可售权益版本：BYOK 订阅、托管订阅、点数加油包
    async with mgr.session_factory() as db:
        db.add_all(
            [
                EntitlementVersion(
                    version_id="agent_byok_pro_30d",
                    blade_tenant_id="000000",
                    title="AI客服平台 BYOK 专业版（30天）",
                    plan_kind="byok_sub",
                    display_items_json=[
                        {"label": "模式", "value": "自带密钥 (BYOK)"},
                        {"label": "期限", "value": "30天"},
                        {"label": "店铺数", "value": "最多3家抖店"},
                    ],
                    quota_spec_json={
                        "duration_days": 30,
                        "max_agents": 5,
                        "max_shops": 3,
                        "rpm": 120,
                    },
                    max_quantity=12,
                    sales_enabled=True,
                ),
                EntitlementVersion(
                    version_id="agent_hosted_pro_30d",
                    blade_tenant_id="000000",
                    title="AI客服平台 托管专业版（30天含5万点数）",
                    plan_kind="hosted_sub",
                    display_items_json=[
                        {"label": "模式", "value": "平台托管"},
                        {"label": "期限", "value": "30天"},
                        {"label": "月赠点数", "value": "50000 Credits"},
                    ],
                    quota_spec_json={"duration_days": 30, "credits": 50000, "max_agents": 5},
                    max_quantity=12,
                    sales_enabled=True,
                ),
                EntitlementVersion(
                    version_id="agent_credits_100k",
                    blade_tenant_id="000000",
                    title="AI客服 托管点数加油包（10万点）",
                    plan_kind="credit_pack",
                    display_items_json=[
                        {"label": "额度", "value": "100000 Credits"},
                        {"label": "有效期", "value": "永久有效"},
                    ],
                    quota_spec_json={"credits": 100000},
                    max_quantity=20,
                    sales_enabled=True,
                ),
                EntitlementVersion(
                    version_id="agent_retired_v1",
                    blade_tenant_id="000000",
                    title="已下架测试版本",
                    plan_kind="credit_pack",
                    quota_spec_json={"credits": 1000},
                    max_quantity=1,
                    sales_enabled=False,
                ),
            ]
        )
        await db.commit()

    yield mgr
    await mgr.dispose()


@pytest.fixture
def memory_queue() -> InMemoryQueueAdapter:
    return InMemoryQueueAdapter()


@pytest_asyncio.fixture
async def client(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(
        settings=test_settings,
        db_manager=db_manager,
        queue=memory_queue,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


def bridge_headers(
    settings: Settings,
    *,
    tenant_id: str = "000000",
    body_obj: dict[str, Any] | None = None,
) -> tuple[dict[str, str], bytes]:
    """构造带合法 HMAC-SHA256 签名的 Go Fulfillment Bridge 请求头与原始字节体。"""
    raw = (
        json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if body_obj is not None
        else b""
    )
    ts = str(int(time.time()))
    sig = sign_hmac_sha256(
        settings.fulfillment_bridge_secret.get_secret_value(), ts, raw, extra=tenant_id
    )
    headers = {
        "Content-Type": "application/json",
        "X-Blade-Tenant-Id": tenant_id,
        "X-Timestamp": ts,
        "X-Signature": sig,
    }
    return headers, raw
