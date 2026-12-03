"""工单 08 端到端验收测试：/healthz/ready 双依赖探针、/metrics 路由模板与业务埋点。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from prometheus_client import CollectorRegistry

from apps.api.deps import InMemoryQueueAdapter
from apps.api.main import create_app
from core.config import Settings
from core.db.base import DatabaseManager


class _FailingQueueAdapter(InMemoryQueueAdapter):
    """模拟 Redis 故障的队列适配器。"""

    async def health_check(self) -> bool:
        return False


class _BrokenSession:
    async def __aenter__(self) -> _BrokenSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("postgres down")

    async def rollback(self) -> None:
        return None


class _BrokenDBManager:
    def session_factory(self) -> _BrokenSession:
        return _BrokenSession()

    async def dispose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_healthz_ready_checks_postgres_and_redis(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    # 1. PG + Redis 均健康 -> 200 ready
    app_ok = create_app(settings=test_settings, db_manager=db_manager, queue=memory_queue)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_ok), base_url="http://testserver"
    ) as ac:
        r_ok = await ac.get("/healthz/ready")
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "ready"
        assert body["checks"] == {"postgres": "ok", "redis": "ok"}

    # 2. Redis 故障 -> 503 且准确标注 redis=error
    app_bad_redis = create_app(
        settings=test_settings,
        db_manager=db_manager,
        queue=_FailingQueueAdapter(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_bad_redis), base_url="http://testserver"
    ) as ac:
        r_redis = await ac.get("/healthz/ready")
        assert r_redis.status_code == 503
        body = r_redis.json()
        assert body["status"] == "not_ready"
        assert body["checks"] == {"postgres": "ok", "redis": "error"}

    # 3. PostgreSQL 故障 -> 503 且准确标注 postgres=error
    app_bad_pg = create_app(
        settings=test_settings,
        db_manager=_BrokenDBManager(),  # type: ignore[arg-type]
        queue=memory_queue,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_bad_pg), base_url="http://testserver"
    ) as ac:
        r_pg = await ac.get("/healthz/ready")
        assert r_pg.status_code == 503
        body = r_pg.json()
        assert body["status"] == "not_ready"
        assert body["checks"] == {"postgres": "error", "redis": "ok"}


@pytest.mark.asyncio
async def test_metrics_endpoint_records_templated_routes_without_high_cardinality(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    registry = CollectorRegistry(auto_describe=True)
    app = create_app(
        settings=test_settings,
        db_manager=db_manager,
        queue=memory_queue,
        metrics_registry=registry,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        # 触发参数化路由 /v1/agents/{agent_id}/chat（未鉴权返回 401，但路由仍会匹配到模板）
        r_chat = await ac.post(
            "/v1/agents/9876543210123456/chat",
            json={
                "conversation_id": "c1",
                "end_user_id": "u1",
                "message": {"text": "hi"},
            },
        )
        assert r_chat.status_code == 401

        r_metrics = await ac.get("/metrics")
        assert r_metrics.status_code == 200
        text = r_metrics.text
        assert 'route="/v1/agents/{agent_id}/chat"' in text
        assert "9876543210123456" not in text
        assert 'route="/metrics"' not in text

        # /metrics 不暴露在公开 OpenAPI 中
        r_openapi = await ac.get("/openapi.json")
        assert "/metrics" not in r_openapi.json()["paths"]
