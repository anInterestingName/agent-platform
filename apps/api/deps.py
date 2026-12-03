"""FastAPI 依赖注入、应用容器与队列/去重抽象。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Annotated, Any, Protocol

import httpx
import structlog
from fastapi import Depends, Header, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from core.billing.service import BillingService
from core.config import Settings
from core.db.base import DatabaseManager
from core.errors import AppError, ErrorCode
from core.guardrails.ecommerce import EcommerceGuardrail
from core.knowledge.retriever import KnowledgeRetriever
from core.model_gateway.gateway import ModelGateway
from core.runtime.registry import AgentRegistry
from core.security.crypto import SecretBox
from core.security.ratelimit import RateLimiterPort
from core.tenancy.auth import (
    ApiKeyPrincipal,
    ConsolePrincipal,
    OIDCVerifier,
    authenticate_api_key,
    normalize_origin,
)
from core.tools.executor import WebhookToolExecutor

logger = structlog.get_logger(__name__)


class AsyncQueuePort(Protocol):
    """异步队列与消息去重端口（生产接 Redis/ARQ，单测可用内存实现）。"""

    async def dedup_and_enqueue(
        self, *, dedup_key: str, task_name: str, payload: dict[str, Any], ttl_seconds: int = 3600
    ) -> bool:
        """若 dedup_key 未出现则入队并返回 True，重复消息返回 False。"""
        ...

    async def health_check(self) -> bool:
        """检测底层队列/Redis 连通性。"""
        ...


class InMemoryQueueAdapter:
    """本地开发与测试用内存去重队列。"""

    def __init__(self) -> None:
        self.seen_keys: set[str] = set()
        self.enqueued: list[tuple[str, dict[str, Any]]] = []

    async def dedup_and_enqueue(
        self, *, dedup_key: str, task_name: str, payload: dict[str, Any], ttl_seconds: int = 3600
    ) -> bool:
        if dedup_key in self.seen_keys:
            return False
        self.seen_keys.add(dedup_key)
        self.enqueued.append((task_name, payload))
        return True

    async def health_check(self) -> bool:
        return True


class RedisArqQueueAdapter:
    """生产环境基于 Redis + ARQ 的防重异步任务入队器（并发安全连接池 + 失败补偿删键）。"""

    def __init__(self, redis_url: str, *, pool: Any = None) -> None:
        self._redis_url = redis_url
        self._pool: Any = pool
        self._pool_lock = asyncio.Lock()

    async def _get_pool(self) -> Any:
        if self._pool is None:
            async with self._pool_lock:
                if self._pool is None:
                    from arq.connections import RedisSettings, create_pool

                    self._pool = await create_pool(RedisSettings.from_dsn(self._redis_url))
        return self._pool

    async def dedup_and_enqueue(
        self, *, dedup_key: str, task_name: str, payload: dict[str, Any], ttl_seconds: int = 3600
    ) -> bool:
        pool = await self._get_pool()
        full_key = f"dedup:{dedup_key}"
        created = await pool.set(full_key, "1", ex=ttl_seconds, nx=True)
        if not created:
            return False
        try:
            await pool.enqueue_job(task_name, payload)
        except Exception:
            # 入队失败时立即释放去重锁，防止平台重试消息在 TTL 内被误判为重复而静默丢失
            try:
                await pool.delete(full_key)
            except Exception as cleanup_exc:
                logger.warning(
                    "dedup_key_cleanup_failed",
                    dedup_key=dedup_key,
                    error_type=type(cleanup_exc).__name__,
                )
            raise
        return True

    async def health_check(self) -> bool:
        try:
            pool = await self._get_pool()
            return bool(await pool.ping())
        except Exception:
            return False

    async def close(self) -> None:
        async with self._pool_lock:
            if self._pool is not None:
                await self._pool.aclose()
                self._pool = None


@dataclass
class AppContainer:
    """集中挂载应用运行时服务实例。"""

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
    extra: dict[str, Any] = field(default_factory=dict)


_console_bearer = HTTPBearer(auto_error=False, scheme_name="ConsoleOIDCBearer")
_open_api_bearer = HTTPBearer(auto_error=False, scheme_name="OpenApiKeyBearer")


def get_container(request: Request) -> AppContainer:
    """从 FastAPI app.state 获取运行时容器。"""
    return request.app.state.container


ContainerDep = Annotated[AppContainer, Depends(get_container)]


async def get_db(container: ContainerDep) -> AsyncIterator[AsyncSession]:
    """为单次请求提供异步数据库会话，异常路径自动回滚防止未决事务污染连接池。"""
    async with container.db_manager.session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


DbSession = Annotated[AsyncSession, Depends(get_db)]


async def require_api_key(
    response: Response,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_open_api_bearer)],
    db: DbSession,
    container: ContainerDep,
    origin: Annotated[str | None, Header()] = None,
) -> ApiKeyPrincipal:
    """校验 Open API Bearer Key、来源白名单与每把 Key 独立的 RPM 限流配额。"""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AppError(ErrorCode.API_KEY_MISSING, http_status=401)
    raw_key = credentials.credentials.strip()
    principal = await authenticate_api_key(db, raw_key)
    if principal is None:
        raise AppError(ErrorCode.API_KEY_INVALID, http_status=401)

    if origin and principal.allowed_origins:
        try:
            req_origin = normalize_origin(origin)
        except ValueError as exc:
            raise AppError(ErrorCode.ORIGIN_FORBIDDEN, http_status=403) from exc
        if req_origin not in principal.allowed_origins:
            raise AppError(ErrorCode.ORIGIN_FORBIDDEN, http_status=403)

    decision = await container.rate_limiter.check(
        key=f"apikey:{principal.api_key_id}",
        limit=principal.rpm_limit,
        window_seconds=60,
    )
    if not decision.allowed:
        raise AppError(
            ErrorCode.RATE_LIMITED,
            http_status=429,
            headers={
                "Retry-After": str(decision.retry_after_seconds),
                "X-RateLimit-Limit": str(decision.limit),
                "X-RateLimit-Remaining": "0",
            },
        )
    response.headers["X-RateLimit-Limit"] = str(decision.limit)
    response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
    return principal


async def require_console_user(
    container: ContainerDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_console_bearer)],
    x_dev_user_id: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_dev_tenant_id: Annotated[str | None, Header(include_in_schema=False)] = "000000",
) -> ConsolePrincipal:
    """校验商家工作台 OIDC 登录态（本地 dev 可开启 OIDC_DEV_BYPASS 调试）。"""
    if credentials is not None and credentials.scheme.lower() == "bearer":
        token = credentials.credentials.strip()
        try:
            return await container.oidc_verifier.verify_bearer(token)
        except Exception as exc:
            raise AppError(ErrorCode.OIDC_TOKEN_INVALID, http_status=401) from exc

    if container.settings.oidc_dev_bypass and x_dev_user_id:
        try:
            uid = int(x_dev_user_id)
        except ValueError as exc:
            raise AppError(
                ErrorCode.INVALID_ARGUMENT, "X-Dev-User-Id 必须为整数", http_status=400
            ) from exc
        return ConsolePrincipal(
            blade_tenant_id=x_dev_tenant_id or "000000",
            blade_user_id=uid,
            account=f"dev-{uid}",
        )

    raise AppError(ErrorCode.UNAUTHENTICATED, http_status=401)


ConsoleUserDep = Annotated[ConsolePrincipal, Depends(require_console_user)]
ApiKeyDep = Annotated[ApiKeyPrincipal, Depends(require_api_key)]
