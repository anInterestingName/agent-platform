"""API 与 ARQ Worker 共享的运行时依赖装配与停机资源释放。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from agents.ecommerce_cs.graph import EcommerceCSAgentRunner
from apps.api.deps import (
    AppContainer,
    AsyncQueuePort,
    InMemoryQueueAdapter,
    RedisArqQueueAdapter,
)
from core.billing.service import BillingService
from core.config import Settings, get_settings
from core.db.base import DatabaseManager
from core.guardrails.ecommerce import EcommerceGuardrail
from core.ids import init_snowflake, init_snowflake_from_redis
from core.knowledge.retriever import KnowledgeRetriever
from core.model_gateway.gateway import ModelGateway
from core.runtime.registry import AgentRegistry
from core.security.crypto import SecretBox
from core.security.ratelimit import InMemoryRateLimiter, RateLimiterPort, RedisRateLimiter
from core.tenancy.auth import OIDCVerifier
from core.tools.executor import WebhookToolExecutor

logger = structlog.get_logger(__name__)


@dataclass
class RuntimeBundle:
    """API 与 Worker 共享的运行时依赖集合，并记录各资源是否由容器负责释放。"""

    settings: Settings
    db_manager: DatabaseManager
    secret_box: SecretBox
    http_client: httpx.AsyncClient
    oidc_verifier: OIDCVerifier
    billing: BillingService
    model_gateway: ModelGateway
    retriever: KnowledgeRetriever
    tool_executor: WebhookToolExecutor
    guardrail: EcommerceGuardrail
    registry: AgentRegistry
    queue: AsyncQueuePort
    rate_limiter: RateLimiterPort
    owns_db_manager: bool = False
    owns_http_client: bool = False
    owns_queue: bool = False
    owns_rate_limiter: bool = False

    def to_app_container(self) -> AppContainer:
        """转换为 FastAPI 路由依赖注入使用的 AppContainer。"""
        return AppContainer(
            settings=self.settings,
            db_manager=self.db_manager,
            secret_box=self.secret_box,
            http_client=self.http_client,
            oidc_verifier=self.oidc_verifier,
            billing=self.billing,
            model_gateway=self.model_gateway,
            retriever=self.retriever,
            tool_executor=self.tool_executor,
            guardrail=self.guardrail,
            registry=self.registry,
            queue=self.queue,
            rate_limiter=self.rate_limiter,
        )


def build_runtime_bundle(
    settings: Settings | None = None,
    *,
    db_manager: DatabaseManager | None = None,
    queue: AsyncQueuePort | None = None,
    model_gateway: ModelGateway | None = None,
    tool_executor: WebhookToolExecutor | None = None,
    http_client: httpx.AsyncClient | None = None,
    oidc_verifier: OIDCVerifier | None = None,
    rate_limiter: RateLimiterPort | None = None,
) -> RuntimeBundle:
    """统一装配数据库、模型网关、工具执行器、护栏、Agent 注册表与限流/队列适配。"""
    cfg = settings or get_settings()

    owns_http_client = http_client is None
    shared_http_client = http_client or httpx.AsyncClient(
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        follow_redirects=False,
    )

    secret_box = SecretBox(cfg.master_encryption_key.get_secret_value())
    owns_db_manager = db_manager is None
    db = db_manager or DatabaseManager(
        cfg.database_url,
        echo=False,
        pool_size=cfg.db_pool_size,
        max_overflow=cfg.db_max_overflow,
        pool_recycle=cfg.db_pool_recycle_seconds,
        pool_timeout=cfg.db_pool_timeout_seconds,
    )
    billing = BillingService()
    gateway = model_gateway or ModelGateway(cfg, secret_box, http_client=shared_http_client)
    retriever = KnowledgeRetriever()
    executor = tool_executor or WebhookToolExecutor(
        secret_box,
        http_client=shared_http_client,
        allow_http_outbound=cfg.app_env in {"dev", "test"},
        allow_private_outbound=cfg.allow_private_outbound_urls,
    )
    guardrail = EcommerceGuardrail()
    verifier = oidc_verifier or OIDCVerifier(cfg, http_client=shared_http_client)

    registry = AgentRegistry()
    registry.register(
        EcommerceCSAgentRunner(
            billing=billing,
            model_gateway=gateway,
            retriever=retriever,
            tool_executor=executor,
            guardrail=guardrail,
        )
    )

    owns_queue = queue is None
    queue_impl: AsyncQueuePort = queue or (
        InMemoryQueueAdapter() if cfg.app_env == "test" else RedisArqQueueAdapter(cfg.redis_url)
    )
    owns_rate_limiter = rate_limiter is None
    limiter_impl: RateLimiterPort = rate_limiter or (
        InMemoryRateLimiter() if cfg.app_env == "test" else RedisRateLimiter(cfg.redis_url)
    )

    return RuntimeBundle(
        settings=cfg,
        db_manager=db,
        secret_box=secret_box,
        http_client=shared_http_client,
        oidc_verifier=verifier,
        billing=billing,
        model_gateway=gateway,
        retriever=retriever,
        tool_executor=executor,
        guardrail=guardrail,
        registry=registry,
        queue=queue_impl,
        rate_limiter=limiter_impl,
        owns_db_manager=owns_db_manager,
        owns_http_client=owns_http_client,
        owns_queue=owns_queue,
        owns_rate_limiter=owns_rate_limiter,
    )


async def init_runtime_snowflake(settings: Settings, *, service_name: str) -> int:
    """按运行环境初始化雪花节点：test 环境使用本地节点，其余环境通过 Redis 动态分配。"""
    if settings.app_env == "test":
        return init_snowflake(settings.snowflake_node_id)
    return await init_snowflake_from_redis(
        settings.redis_url,
        service_name=service_name,
        explicit_node_id=settings.snowflake_node_id,
    )


async def close_runtime_bundle(bundle: RuntimeBundle) -> None:
    """释放运行时容器自身创建的底层连接与客户端，外部注入依赖保持原生命周期。"""
    errors: list[Exception] = []
    steps: list[tuple[str, Any]] = []

    if bundle.owns_queue and isinstance(bundle.queue, RedisArqQueueAdapter):
        steps.append(("queue", bundle.queue.close))
    if bundle.owns_rate_limiter:
        steps.append(("rate_limiter", bundle.rate_limiter.close))
    if bundle.owns_http_client:
        steps.append(("http_client", bundle.http_client.aclose))
    if bundle.owns_db_manager:
        steps.append(("db_manager", bundle.db_manager.dispose))

    for resource_name, closer in steps:
        try:
            await closer()
        except Exception as exc:
            logger.exception("runtime_resource_close_failed", resource=resource_name)
            errors.append(exc)

    if errors:
        raise errors[0]
