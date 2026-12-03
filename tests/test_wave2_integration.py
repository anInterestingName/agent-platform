"""Wave 2 端到端集成测试（工单 02/03/04）：异步 OIDC、409 冲突、队列补偿、限流与 CORS。"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from apps.api.deps import InMemoryQueueAdapter, RedisArqQueueAdapter
from apps.api.main import create_app
from core.config import Settings
from core.db.base import DatabaseManager
from core.security.ratelimit import InMemoryRateLimiter


def _make_rsa_jwk(kid: str = "blade-key-1") -> tuple[rsa.RSAPrivateKey, dict[str, Any]]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(priv.public_key()))
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    return priv, jwk


@pytest.mark.asyncio
async def test_console_oidc_bearer_e2e_with_go_blade_claims(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    priv, jwk = _make_rsa_jwk()
    jwks_hits = 0

    def jwks_handler(request: httpx.Request) -> httpx.Response:
        nonlocal jwks_hits
        jwks_hits += 1
        return httpx.Response(200, json={"keys": [jwk]})

    cfg = test_settings.model_copy(
        update={
            "oidc_dev_bypass": False,
            "oidc_issuer": "https://hydra.example.com/",
            "oidc_jwks_url": "https://hydra.example.com/.well-known/jwks.json",
            "oidc_audience": "agent-platform",
        }
    )
    shared_client = httpx.AsyncClient(transport=httpx.MockTransport(jwks_handler))
    app = create_app(
        settings=cfg,
        db_manager=db_manager,
        queue=memory_queue,
        http_client=shared_client,
    )
    try:
        now = int(time.time())
        valid_token = jwt.encode(
            {
                "iss": "https://hydra.example.com/",
                "aud": "agent-platform",
                "sub": "100001:9001001",
                "exp": now + 300,
                "ext": {
                    "tenant_id": "100001",
                    "user_id": "9001001",
                    "account": "shop_owner",
                    "category": "access_token",
                },
            },
            priv,
            algorithm="RS256",
            headers={"kid": "blade-key-1"},
        )
        bad_id_token = jwt.encode(
            {
                "iss": "https://hydra.example.com/",
                "aud": "agent-platform",
                "sub": "100001:9001001",
                "exp": now + 300,
                "tenant_id": "100001",
            },
            priv,
            algorithm="RS256",
            headers={"kid": "blade-key-1"},
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as ac:
            r_ok = await ac.get(
                "/console/workspace/me",
                headers={"Authorization": f"Bearer {valid_token}"},
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["success"] is True

            # 二次请求命中 JWKS 缓存
            r_ok2 = await ac.get(
                "/console/workspace/me",
                headers={"Authorization": f"Bearer {valid_token}"},
            )
            assert r_ok2.status_code == 200
            assert jwks_hits == 1

            # 缺少 category=access_token 的 ID Token 被拒绝
            r_bad = await ac.get(
                "/console/workspace/me",
                headers={"Authorization": f"Bearer {bad_id_token}"},
            )
            assert r_bad.status_code == 401
            assert r_bad.json()["success"] is False
    finally:
        await shared_client.aclose()


@pytest.mark.asyncio
async def test_duplicate_tool_name_returns_409_conflict(client: httpx.AsyncClient) -> None:
    r_agent = await client.post(
        "/console/agents",
        headers={"X-Dev-User-Id": "9101"},
        json={"name": "冲突测试客服", "billing_mode": "hosted"},
    )
    agent_id = r_agent.json()["data"]["id"]
    payload = {
        "name": "dup_tool",
        "endpoint_url": "https://api.example.com/tool",
    }
    r1 = await client.post(
        f"/console/agents/{agent_id}/tools",
        headers={"X-Dev-User-Id": "9101"},
        json=payload,
    )
    assert r1.status_code == 200

    r2 = await client.post(
        f"/console/agents/{agent_id}/tools",
        headers={"X-Dev-User-Id": "9101"},
        json=payload,
    )
    assert r2.status_code == 409
    assert r2.json()["success"] is False


@pytest.mark.asyncio
async def test_redis_queue_adapter_releases_dedup_key_on_enqueue_failure() -> None:
    class FakePool:
        def __init__(self) -> None:
            self.keys: set[str] = set()
            self.fail_next = True
            self.jobs: list[tuple[str, dict[str, Any]]] = []

        async def set(self, key: str, _val: str, *, ex: int, nx: bool) -> bool:
            if nx and key in self.keys:
                return False
            self.keys.add(key)
            return True

        async def enqueue_job(self, name: str, payload: dict[str, Any]) -> None:
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("redis timeout")
            self.jobs.append((name, payload))

        async def delete(self, key: str) -> None:
            self.keys.discard(key)

        async def aclose(self) -> None:
            return None

    pool = FakePool()
    adapter = RedisArqQueueAdapter("redis://localhost:6379/0", pool=pool)
    with pytest.raises(RuntimeError, match="redis timeout"):
        await adapter.dedup_and_enqueue(
            dedup_key="douyin:s1:m1", task_name="t1", payload={"msg_id": "m1"}
        )
    # 失败后去重键必须被补偿清理，重推消息可以成功入队
    assert "dedup:douyin:s1:m1" not in pool.keys
    enqueued = await adapter.dedup_and_enqueue(
        dedup_key="douyin:s1:m1", task_name="t1", payload={"msg_id": "m1"}
    )
    assert enqueued is True
    assert len(pool.jobs) == 1

    # 同消息再次重推则被去重拦截
    dup = await adapter.dedup_and_enqueue(
        dedup_key="douyin:s1:m1", task_name="t1", payload={"msg_id": "m1"}
    )
    assert dup is False


@pytest.mark.asyncio
async def test_open_api_rpm_limit_allowed_origins_cors_toggle_and_body_limit(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    # 1. 默认 CORS 配置为空 -> 不输出 Access-Control-Allow-Origin
    now_box = [1000.0]
    limiter = InMemoryRateLimiter(clock=lambda: now_box[0])
    app_no_cors = create_app(
        settings=test_settings.model_copy(
            update={"cors_allowed_origins": [], "max_request_body_bytes": 1024}
        ),
        db_manager=db_manager,
        queue=memory_queue,
        rate_limiter=limiter,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_no_cors), base_url="http://testserver"
    ) as ac:
        r_health = await ac.get("/healthz/live", headers={"Origin": "https://console.example.com"})
        assert "access-control-allow-origin" not in r_health.headers

        # 签发 rpm_limit=2 且限定 allowed_origins 的 API Key
        r_key = await ac.post(
            "/console/api-keys",
            headers={"X-Dev-User-Id": "9201"},
            json={
                "name": "limited-key",
                "rpm_limit": 2,
                "allowed_origins": ["https://shop.example.com"],
            },
        )
        assert r_key.status_code == 200
        api_key = r_key.json()["data"]["api_key"]

        # 非法 Origin 返回 403 ORIGIN_FORBIDDEN
        r_forbid = await ac.post(
            "/v1/knowledge/chunks",
            headers={"Authorization": f"Bearer {api_key}", "Origin": "https://evil.example.com"},
            json=[{"content": "test"}],
        )
        assert r_forbid.status_code == 403
        assert r_forbid.json()["error"]["code"] == "ORIGIN_FORBIDDEN"

        # 合法 Origin：前 2 次 200，第 3 次 429 RATE_LIMITED
        for idx in range(2):
            r_ok = await ac.post(
                "/v1/knowledge/chunks",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Origin": "https://shop.example.com",
                },
                json=[{"content": f"doc-{idx}"}],
            )
            assert r_ok.status_code == 200
            assert r_ok.headers["X-RateLimit-Limit"] == "2"

        r_429 = await ac.post(
            "/v1/knowledge/chunks",
            headers={"Authorization": f"Bearer {api_key}", "Origin": "https://shop.example.com"},
            json=[{"content": "doc-over"}],
        )
        assert r_429.status_code == 429
        assert r_429.json()["error"]["code"] == "RATE_LIMITED"
        assert int(r_429.headers["Retry-After"]) >= 1

        # 窗口滑过 61 秒后恢复
        now_box[0] += 61.0
        r_recover = await ac.post(
            "/v1/knowledge/chunks",
            headers={"Authorization": f"Bearer {api_key}"},
            json=[{"content": "doc-recovered"}],
        )
        assert r_recover.status_code == 200

        # 超过 max_request_body_bytes(1024) 的普通请求 -> 413 PAYLOAD_TOO_LARGE
        r_413 = await ac.post(
            "/console/agents",
            headers={"X-Dev-User-Id": "9201"},
            json={"name": "A" * 2000},
        )
        assert r_413.status_code == 413
        assert r_413.json()["code"] == 413

    # 2. 开启 cors_allowed_origins 白名单 -> 正确响应 CORS 预检与跨域头
    app_with_cors = create_app(
        settings=test_settings.model_copy(
            update={"cors_allowed_origins": ["https://console.example.com"]}
        ),
        db_manager=db_manager,
        queue=memory_queue,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_with_cors), base_url="http://testserver"
    ) as ac:
        r_preflight = await ac.options(
            "/console/workspace/me",
            headers={
                "Origin": "https://console.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert r_preflight.status_code == 200
        assert (
            r_preflight.headers.get("access-control-allow-origin") == "https://console.example.com"
        )
        assert r_preflight.headers.get("access-control-allow-credentials") == "true"


@pytest.mark.asyncio
async def test_concurrent_workspace_creation_returns_same_workspace(
    tmp_path: Any,
) -> None:
    from core.db.base import Base
    from core.tenancy.auth import get_or_create_owner_workspace

    # 内存 SQLite 使用 StaticPool 单连接不支持多事务并发，改用临时文件 SQLite 模拟独立连接并发
    db_file = tmp_path / "ws_concurrent.db"
    mgr = DatabaseManager(f"sqlite+aiosqlite:///{db_file}", echo=False)
    try:
        async with mgr.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async def worker() -> int:
            async with mgr.session_factory() as db:
                ws = await get_or_create_owner_workspace(
                    db, blade_tenant_id="000000", blade_user_id=95555, actor_user_id=95555
                )
                await db.commit()
                return ws.id

        ids = await asyncio.gather(*(worker() for _ in range(5)))
        assert len(set(ids)) == 1
    finally:
        await mgr.dispose()
