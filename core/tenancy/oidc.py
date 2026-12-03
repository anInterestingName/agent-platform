"""纯异步 Ory Hydra OIDC 令牌验签器，严格对齐 go-blade JWKS 与 BladeClaims 契约。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
import structlog
from jwt import PyJWK, PyJWKSet

from core.config import Settings

logger = structlog.get_logger(__name__)

ALLOWED_OIDC_ALGORITHMS: tuple[str, ...] = ("RS256", "ES256")
_MAX_KID_LENGTH = 256
_MAX_JWKS_BODY_BYTES = 1024 * 1024  # 1 MiB，与 go-blade/pkg/jwt/jwks.go 上限一致
_JWKS_FETCH_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class ConsolePrincipal:
    """商家控制台已认证操作主体（来自 Ory Hydra OIDC）。"""

    blade_tenant_id: str
    blade_user_id: int
    account: str = ""


def _resolve_business_claim(claims: dict[str, Any], ext: dict[str, Any], key: str) -> Any:
    """按 Hydra 契约优先读取 ext 扩展声明，缺失时回退至顶层声明。"""
    if key in ext and ext[key] is not None:
        return ext[key]
    return claims.get(key)


def _parse_subject(raw_sub: Any) -> tuple[str, int]:
    """严格按 `<tenant_id>:<user_id>` 拆分并校验 sub 声明。"""
    if not isinstance(raw_sub, str) or not raw_sub:
        raise ValueError("OIDC Token 缺少合法 sub 声明")
    sub_tenant_id, sep, sub_user_id_str = raw_sub.partition(":")
    if (
        not sep
        or not sub_tenant_id
        or sub_tenant_id.strip() != sub_tenant_id
        or ":" in sub_user_id_str
        or not sub_user_id_str
        or not (sub_user_id_str.isascii() and sub_user_id_str.isdigit())
    ):
        raise ValueError("OIDC Token sub 格式必须为 <tenant_id>:<user_id>")

    blade_user_id = int(sub_user_id_str)
    if blade_user_id <= 0 or f"{sub_tenant_id}:{blade_user_id}" != raw_sub:
        raise ValueError("OIDC Token sub 中的用户标识无效")
    return sub_tenant_id, blade_user_id


def _parse_optional_user_id(raw_user_id: Any) -> int | None:
    """解析可选的 user_id 业务声明（兼容字符串雪花 ID 与整数）。"""
    if raw_user_id is None or raw_user_id == "":
        return None
    if isinstance(raw_user_id, bool):
        raise ValueError("OIDC Token user_id 声明类型无效")
    if isinstance(raw_user_id, int):
        if raw_user_id <= 0:
            raise ValueError("OIDC Token user_id 声明必须为正整数")
        return raw_user_id
    if isinstance(raw_user_id, str):
        if not (raw_user_id.isascii() and raw_user_id.isdigit()):
            raise ValueError("OIDC Token user_id 声明格式无效")
        parsed = int(raw_user_id)
        if parsed <= 0:
            raise ValueError("OIDC Token user_id 声明必须为正整数")
        return parsed
    raise ValueError("OIDC Token user_id 声明类型无效")


def _extract_account(claims: dict[str, Any], ext: dict[str, Any]) -> str:
    """按优先级提取账号标识：优先 ext.account，其次顶层 account / preferred_username。"""
    for candidate in (
        ext.get("account"),
        claims.get("account"),
        ext.get("preferred_username"),
        claims.get("preferred_username"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


class OIDCVerifier:
    """基于异步 httpx 与进程内 TTL 缓存的 Ory Hydra OIDC 访问令牌验签器。"""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
        *,
        jwks_ttl_seconds: float = 300.0,
        refresh_cooldown_seconds: float = 10.0,
    ) -> None:
        if jwks_ttl_seconds <= 0:
            raise ValueError("jwks_ttl_seconds 必须大于 0")
        if refresh_cooldown_seconds < 0:
            raise ValueError("refresh_cooldown_seconds 不能为负数")
        self._settings = settings
        self._http_client = http_client
        self._jwks_ttl_seconds = jwks_ttl_seconds
        self._refresh_cooldown_seconds = refresh_cooldown_seconds
        self._jwk_set: PyJWKSet | None = None
        self._keys_by_kid: dict[str, PyJWK] = {}
        self._fetched_at: float | None = None
        self._last_forced_refresh_at: float | None = None
        self._refresh_lock = asyncio.Lock()

    async def verify_bearer(self, token: str) -> ConsolePrincipal:
        """异步验签 Ory Hydra Access Token 并解析为商家控制台操作主体。"""
        raw_token = token.strip()
        if not raw_token:
            raise ValueError("OIDC Token 不能为空")

        issuer = self._settings.oidc_issuer.strip()
        audience = self._settings.oidc_audience.strip()
        if not issuer or not audience or not self._settings.oidc_jwks_url.strip():
            raise ValueError("OIDC 验签配置不完整（缺少 issuer / audience / jwks_url）")

        header = jwt.get_unverified_header(raw_token)
        alg = header.get("alg")
        if not isinstance(alg, str) or alg not in ALLOWED_OIDC_ALGORITHMS:
            raise ValueError(f"不支持的 OIDC 签名算法: {alg!r}")

        kid = header.get("kid")
        if not isinstance(kid, str) or not kid or len(kid) > _MAX_KID_LENGTH:
            raise ValueError("OIDC Token Header 缺少合法 kid")

        signing_key = await self._get_signing_key(kid=kid, alg=alg)
        claims = jwt.decode(
            raw_token,
            signing_key.key,
            algorithms=list(ALLOWED_OIDC_ALGORITHMS),
            audience=audience,
            issuer=issuer,
            options={
                "require": ["exp", "sub", "iss", "aud"],
                "verify_signature": True,
                "verify_exp": True,
                "verify_iss": True,
                "verify_aud": True,
            },
        )
        return self._extract_principal(claims)

    def _is_cache_valid(self, now: float) -> bool:
        return (
            self._jwk_set is not None
            and self._fetched_at is not None
            and (now - self._fetched_at) < self._jwks_ttl_seconds
        )

    @staticmethod
    def _validate_jwk_alg(signing_key: PyJWK, header_alg: str) -> None:
        if signing_key.algorithm_name and signing_key.algorithm_name != header_alg:
            raise ValueError(
                f"OIDC Token 算法 {header_alg} 与 JWK 算法 {signing_key.algorithm_name} 不匹配"
            )

    async def _get_signing_key(self, *, kid: str, alg: str) -> PyJWK:
        now = time.monotonic()
        if self._is_cache_valid(now):
            cached = self._keys_by_kid.get(kid)
            if cached is not None:
                self._validate_jwk_alg(cached, alg)
                return cached

        # 使用进程内异步锁防止缓存失效或密钥轮转瞬间的并发击穿（Singleflight）
        async with self._refresh_lock:
            now = time.monotonic()
            if self._is_cache_valid(now):
                cached = self._keys_by_kid.get(kid)
                if cached is not None:
                    self._validate_jwk_alg(cached, alg)
                    return cached

                # 仅在冷却期外允许因未知 kid 触发一次强制刷新，避免伪造 kid 放大请求压垮 JWKS 端点
                if (
                    self._last_forced_refresh_at is not None
                    and (now - self._last_forced_refresh_at) < self._refresh_cooldown_seconds
                ):
                    raise ValueError(f"JWKS 未命中 kid={kid} 且处于强制刷新冷却期内")
                self._last_forced_refresh_at = now
                await self._refresh_jwks_locked()
            else:
                await self._refresh_jwks_locked()

            signing_key = self._keys_by_kid.get(kid)
            if signing_key is None:
                raise ValueError(f"JWKS 中未找到 kid={kid} 对应的签名公钥")
            self._validate_jwk_alg(signing_key, alg)
            return signing_key

    async def _refresh_jwks_locked(self) -> None:
        jwks_url = self._settings.oidc_jwks_url.strip()
        try:
            if self._http_client is not None:
                resp = await self._http_client.get(
                    jwks_url,
                    timeout=_JWKS_FETCH_TIMEOUT_SECONDS,
                    follow_redirects=False,
                )
            else:
                async with httpx.AsyncClient(
                    timeout=_JWKS_FETCH_TIMEOUT_SECONDS,
                    follow_redirects=False,
                ) as client:
                    resp = await client.get(jwks_url)
        except httpx.HTTPError as exc:
            logger.warning("oidc_jwks_fetch_error", error_type=type(exc).__name__)
            raise ValueError("拉取 OIDC JWKS 公钥集失败") from exc

        if resp.status_code != 200:
            logger.warning("oidc_jwks_non_200", status_code=resp.status_code)
            raise ValueError(f"拉取 OIDC JWKS 返回异常状态码: {resp.status_code}")

        if len(resp.content) > _MAX_JWKS_BODY_BYTES:
            raise ValueError("OIDC JWKS 响应体超过安全上限")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise ValueError("OIDC JWKS 响应不是合法 JSON") from exc

        if not isinstance(payload, dict):
            raise ValueError("OIDC JWKS 响应必须为 JSON 对象")

        jwk_set = PyJWKSet.from_dict(payload)
        keys_by_kid: dict[str, PyJWK] = {}
        for jwk in jwk_set.keys:
            if not jwk.key_id:
                continue
            if jwk.public_key_use not in (None, "", "sig"):
                continue
            if jwk.algorithm_name not in ALLOWED_OIDC_ALGORITHMS:
                continue
            keys_by_kid[jwk.key_id] = jwk

        self._jwk_set = jwk_set
        self._keys_by_kid = keys_by_kid
        self._fetched_at = time.monotonic()

    @staticmethod
    def _extract_principal(claims: dict[str, Any]) -> ConsolePrincipal:
        raw_ext = claims.get("ext")
        if raw_ext is None:
            ext: dict[str, Any] = {}
        elif isinstance(raw_ext, dict):
            ext = raw_ext
        else:
            raise ValueError("OIDC Token ext 声明必须为对象")

        # 严格校验访问令牌类别，拒绝 ID Token（缺省 category）与 Refresh Token
        category = _resolve_business_claim(claims, ext, "category")
        if category != "access_token":
            raise ValueError("OIDC Token 类别必须为 access_token")

        sub_tenant_id, blade_user_id = _parse_subject(claims.get("sub"))

        raw_tenant_id = _resolve_business_claim(claims, ext, "tenant_id")
        if not isinstance(raw_tenant_id, str) or not raw_tenant_id.strip():
            raise ValueError("OIDC Token 缺少 tenant_id 声明")
        if raw_tenant_id != sub_tenant_id:
            raise ValueError("OIDC Token sub 租户标识与 tenant_id 声明不一致")

        claim_user_id = _parse_optional_user_id(_resolve_business_claim(claims, ext, "user_id"))
        if claim_user_id is not None and claim_user_id != blade_user_id:
            raise ValueError("OIDC Token sub 用户标识与 user_id 声明不一致")

        return ConsolePrincipal(
            blade_tenant_id=sub_tenant_id,
            blade_user_id=blade_user_id,
            account=_extract_account(claims, ext),
        )
