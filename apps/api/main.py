"""FastAPI 应用装配工厂（使用 uvicorn --factory 模式启动，无导入期副作用）。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import CollectorRegistry

from apps.api.deps import AsyncQueuePort
from apps.api.routers import (
    console,
    health,
    internal_fulfillment,
    open_v1,
    webhooks_douyin,
)
from apps.runtime import build_runtime_bundle, close_runtime_bundle, init_runtime_snowflake
from core.config import Settings, get_settings
from core.db.base import DatabaseManager
from core.logging import configure_logging
from core.metrics import MetricsMiddleware, render_metrics
from core.model_gateway.gateway import ModelGateway
from core.response import RequestIDMiddleware, register_exception_handlers
from core.security.body_limit import BodySizeLimitMiddleware
from core.security.ratelimit import RateLimiterPort
from core.tenancy.auth import OIDCVerifier
from core.tools.executor import WebhookToolExecutor


def create_app(
    *,
    settings: Settings | None = None,
    db_manager: DatabaseManager | None = None,
    queue: AsyncQueuePort | None = None,
    model_gateway: ModelGateway | None = None,
    tool_executor: WebhookToolExecutor | None = None,
    http_client: httpx.AsyncClient | None = None,
    oidc_verifier: OIDCVerifier | None = None,
    rate_limiter: RateLimiterPort | None = None,
    metrics_registry: CollectorRegistry | None = None,
) -> FastAPI:
    """构建支持依赖注入的 FastAPI 应用实例。"""
    cfg = settings or get_settings()
    configure_logging(cfg.log_level, app_env=cfg.app_env)

    bundle = build_runtime_bundle(
        cfg,
        db_manager=db_manager,
        queue=queue,
        model_gateway=model_gateway,
        tool_executor=tool_executor,
        http_client=http_client,
        oidc_verifier=oidc_verifier,
        rate_limiter=rate_limiter,
    )
    container = bundle.to_app_container()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.container = container
        app.state.runtime_bundle = bundle
        await init_runtime_snowflake(cfg, service_name="agent-platform-api")
        try:
            yield
        finally:
            await close_runtime_bundle(bundle)

    expose_docs = cfg.app_env != "prod" or cfg.enable_docs_in_prod
    app = FastAPI(
        title="Multi-Agent Platform Execution API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if expose_docs else None,
        redoc_url="/redoc" if expose_docs else None,
        openapi_url="/openapi.json" if expose_docs else None,
    )
    app.state.container = container
    app.state.runtime_bundle = bundle

    # 中间件按栈顺序后进先出：RequestID -> CORS（按配置开关）-> Metrics -> BodySizeLimit
    bulk_max_bytes = max(cfg.max_request_body_bytes, 4 * 1024 * 1024)
    app.add_middleware(
        BodySizeLimitMiddleware,
        default_max_bytes=cfg.max_request_body_bytes,
        path_limits={
            "/v1/products/sync": bulk_max_bytes,
            "/v1/knowledge/chunks": bulk_max_bytes,
        },
    )
    if cfg.enable_metrics:
        app.add_middleware(MetricsMiddleware, registry=metrics_registry)
    if cfg.cors_allowed_origins:
        allow_wildcard = "*" in cfg.cors_allowed_origins
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.cors_allowed_origins,
            allow_credentials=not allow_wildcard,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["X-Request-Id", "X-RateLimit-Limit", "X-RateLimit-Remaining"],
        )
    app.add_middleware(RequestIDMiddleware)
    register_exception_handlers(app)

    if cfg.enable_metrics:

        @app.get("/metrics", include_in_schema=False)
        async def prometheus_metrics() -> Response:
            payload, content_type = render_metrics(registry=metrics_registry)
            return Response(content=payload, media_type=content_type)

    app.include_router(health.router)
    app.include_router(internal_fulfillment.router)
    app.include_router(open_v1.router)
    app.include_router(console.router)
    app.include_router(webhooks_douyin.router)
    return app
