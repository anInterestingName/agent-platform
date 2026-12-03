"""商家控制台 OIDC（Ory Hydra）鉴权与 Open API Key 校验。"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import ApiKey, Workspace, utc_now
from core.security.crypto import sha256_hex
from core.tenancy.oidc import ConsolePrincipal, OIDCVerifier

__all__ = [
    "ApiKeyPrincipal",
    "ConsolePrincipal",
    "OIDCVerifier",
    "authenticate_api_key",
    "generate_api_key",
    "get_or_create_owner_workspace",
    "normalize_origin",
]

_LAST_USED_TOUCH_INTERVAL_SECONDS = 60.0


@dataclass(frozen=True)
class ApiKeyPrincipal:
    """Open API 调用凭证解析结果。"""

    api_key_id: int
    workspace_id: int
    allowed_agent_ids: tuple[int, ...]
    rpm_limit: int
    allowed_origins: tuple[str, ...] = ()


def normalize_origin(origin: str) -> str:
    """规范化浏览器 Origin（仅保留 scheme://host[:port]，小写且无尾部斜杠）。"""
    cleaned = origin.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"非法的 Origin 格式: {origin}")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError(f"Origin 不允许包含路径或查询参数: {origin}")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def generate_api_key(prefix: str = "agk_live_") -> tuple[str, str, str]:
    """生成高熵 API Key，返回 (plaintext, key_prefix, key_hash)。"""
    raw = prefix + secrets.token_urlsafe(32)
    return raw, raw[:14], sha256_hex(raw)


async def authenticate_api_key(db: AsyncSession, raw_key: str) -> ApiKeyPrincipal | None:
    """按 SHA-256 摘要校验未删除且启用的 API Key，并按 60 秒节流刷新最近使用时间。"""
    if not raw_key:
        return None
    key_hash = sha256_hex(raw_key.strip())
    stmt = select(ApiKey).where(
        ApiKey.key_hash == key_hash,
        ApiKey.status == 1,
        ApiKey.is_deleted == 0,
    )
    api_key = (await db.execute(stmt)).scalar_one_or_none()
    if api_key is None:
        return None

    now = utc_now()
    should_touch = (
        api_key.last_used_at is None
        or (now - _as_utc(api_key.last_used_at)).total_seconds()
        >= _LAST_USED_TOUCH_INTERVAL_SECONDS
    )
    if should_touch:
        api_key.last_used_at = now
        await db.flush()

    raw_origins = api_key.allowed_origins or []
    normalized_origins: list[str] = []
    for item in raw_origins:
        if isinstance(item, str) and item.strip():
            try:
                normalized_origins.append(normalize_origin(item))
            except ValueError:
                normalized_origins.append(item.strip().lower().rstrip("/"))

    return ApiKeyPrincipal(
        api_key_id=api_key.id,
        workspace_id=api_key.workspace_id,
        allowed_agent_ids=tuple(int(x) for x in (api_key.allowed_agent_ids or [])),
        rpm_limit=api_key.rpm_limit,
        allowed_origins=tuple(normalized_origins),
    )


async def get_or_create_owner_workspace(
    db: AsyncSession,
    *,
    blade_tenant_id: str,
    blade_user_id: int,
    actor_user_id: int = 0,
    default_name: str | None = None,
) -> Workspace:
    """按 (blade_tenant_id, blade_user_id) 并发安全地查找或初始化未删除工作空间。"""
    stmt = select(Workspace).where(
        Workspace.blade_tenant_id == blade_tenant_id,
        Workspace.owner_blade_user_id == blade_user_id,
        Workspace.is_deleted == 0,
    )
    ws = (await db.execute(stmt)).scalar_one_or_none()
    if ws is not None:
        return ws

    try:
        async with db.begin_nested():
            ws = Workspace(
                blade_tenant_id=blade_tenant_id,
                owner_blade_user_id=blade_user_id,
                name=default_name or f"Workspace-{blade_user_id}",
                created_by=actor_user_id,
                updated_by=actor_user_id,
                status=1,
                is_deleted=0,
            )
            db.add(ws)
            await db.flush()
            return ws
    except IntegrityError:
        existing = (await db.execute(stmt)).scalar_one_or_none()
        if existing is not None:
            return existing
        raise
