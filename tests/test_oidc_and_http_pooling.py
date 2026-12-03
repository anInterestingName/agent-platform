"""异步 OIDC 验签（对齐 go-blade Hydra 契约）与 ModelGateway httpx 连接池复用测试。"""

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
from pydantic import SecretStr

from core.config import Settings
from core.db.base import DatabaseManager
from core.db.models import Agent
from core.model_gateway.gateway import ModelGateway
from core.security.crypto import SecretBox
from core.tenancy.oidc import ConsolePrincipal, OIDCVerifier

OIDC_ISSUER = "https://hydra.go-blade.test/"
OIDC_JWKS_URL = "https://hydra.go-blade.test/.well-known/jwks.json"
OIDC_AUDIENCE = "https://api.go-blade.test"


def _generate_rsa_jwk(kid: str) -> tuple[rsa.RSAPrivateKey, dict[str, Any]]:
    """现场生成 RSA-2048 密钥对并返回 (私钥, 标准签名 JWK 字典)。"""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk_dict.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return private_key, jwk_dict


def _sign_hydra_token(
    private_key: rsa.RSAPrivateKey,
    *,
    kid: str,
    sub: str = "100001:123456789",
    iss: str = OIDC_ISSUER,
    aud: str | list[str] = OIDC_AUDIENCE,
    exp_offset_seconds: int | None = 300,
    ext: dict[str, Any] | None = None,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    """按 go-blade Ory Hydra 结构签发 RS256 测试令牌。"""
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": sub,
        "iss": iss,
        "aud": aud,
        "iat": now,
    }
    if exp_offset_seconds is not None:
        payload["exp"] = now + exp_offset_seconds
    if ext is not None:
        payload["ext"] = ext
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid})


def _oidc_settings() -> Settings:
    return Settings(
        app_env="test",
        oidc_issuer=OIDC_ISSUER,
        oidc_jwks_url=OIDC_JWKS_URL,
        oidc_audience=OIDC_AUDIENCE,
        oidc_dev_bypass=False,
    )


def _mock_jwks_client(jwks_state: dict[str, Any]) -> httpx.AsyncClient:
    """构造返回可变 JWKS 集合并统计 HTTP 拉取次数的 MockTransport 客户端。"""

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == OIDC_JWKS_URL
        jwks_state["fetches"] += 1
        return httpx.Response(200, json={"keys": list(jwks_state["keys"])})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_oidc_verify_standard_go_blade_hydra_access_token() -> None:
    """标准 go-blade Hydra Access Token 验签通过并正确解析主体信息。"""
    priv_key, jwk = _generate_rsa_jwk("hydra-k1")
    state: dict[str, Any] = {"keys": [jwk], "fetches": 0}

    async with _mock_jwks_client(state) as http_client:
        verifier = OIDCVerifier(_oidc_settings(), http_client=http_client)
        token = _sign_hydra_token(
            priv_key,
            kid="hydra-k1",
            sub="100001:123456789",
            aud=[OIDC_AUDIENCE, "https://extra.go-blade.test"],
            ext={
                "tenant_id": "100001",
                "user_id": "123456789",
                "account": "merchant_a",
                "category": "access_token",
            },
        )
        principal = await verifier.verify_bearer(token)
        assert principal == ConsolePrincipal(
            blade_tenant_id="100001",
            blade_user_id=123456789,
            account="merchant_a",
        )
        assert state["fetches"] == 1

        # 顶层声明与 preferred_username 回退场景同样支持
        fallback_token = _sign_hydra_token(
            priv_key,
            kid="hydra-k1",
            sub="100001:987654321",
            extra_claims={
                "tenant_id": "100001",
                "category": "access_token",
                "preferred_username": "merchant_fallback",
            },
        )
        fallback_principal = await verifier.verify_bearer(fallback_token)
        assert fallback_principal == ConsolePrincipal(
            blade_tenant_id="100001",
            blade_user_id=987654321,
            account="merchant_fallback",
        )
        assert state["fetches"] == 1


@pytest.mark.parametrize(
    ("sub", "ext", "extra_claims"),
    [
        # sub 租户与 ext.tenant_id 不一致
        (
            "100001:123456789",
            {"tenant_id": "999999", "account": "merchant_a", "category": "access_token"},
            None,
        ),
        # 缺失 tenant_id 声明
        (
            "100001:123456789",
            {"account": "merchant_a", "category": "access_token"},
            None,
        ),
        # sub 缺少 <tenant_id>:<user_id> 分隔格式
        (
            "123456789",
            {"tenant_id": "100001", "account": "merchant_a", "category": "access_token"},
            None,
        ),
        # ext.user_id 与 sub 中 user_id 不一致
        (
            "100001:123456789",
            {
                "tenant_id": "100001",
                "user_id": "999999999",
                "account": "merchant_a",
                "category": "access_token",
            },
            None,
        ),
        # 缺少 category（典型 ID Token）
        (
            "100001:123456789",
            {"tenant_id": "100001", "account": "merchant_a"},
            None,
        ),
        # Refresh Token 被当作 Access Token 使用
        (
            "100001:123456789",
            {"tenant_id": "100001", "account": "merchant_a", "category": "refresh_token"},
            None,
        ),
    ],
)
async def test_oidc_rejects_invalid_business_claims(
    sub: str,
    ext: dict[str, Any] | None,
    extra_claims: dict[str, Any] | None,
) -> None:
    """租户不匹配、sub 非法或非 access_token 类别均必须被拒绝。"""
    priv_key, jwk = _generate_rsa_jwk("hydra-k1")
    state: dict[str, Any] = {"keys": [jwk], "fetches": 0}

    async with _mock_jwks_client(state) as http_client:
        verifier = OIDCVerifier(_oidc_settings(), http_client=http_client)
        token = _sign_hydra_token(
            priv_key,
            kid="hydra-k1",
            sub=sub,
            ext=ext,
            extra_claims=extra_claims,
        )
        with pytest.raises(ValueError):
            await verifier.verify_bearer(token)


async def test_oidc_rejects_bad_issuer_audience_or_expired_token() -> None:
    """iss/aud 不匹配、已过期或缺少 exp 声明的令牌均被严格拒绝。"""
    priv_key, jwk = _generate_rsa_jwk("hydra-k1")
    state: dict[str, Any] = {"keys": [jwk], "fetches": 0}
    valid_ext = {"tenant_id": "100001", "account": "merchant_a", "category": "access_token"}

    async with _mock_jwks_client(state) as http_client:
        verifier = OIDCVerifier(_oidc_settings(), http_client=http_client)

        bad_iss_token = _sign_hydra_token(
            priv_key,
            kid="hydra-k1",
            iss="https://evil-issuer.test/",
            ext=valid_ext,
        )
        with pytest.raises(jwt.InvalidIssuerError):
            await verifier.verify_bearer(bad_iss_token)

        bad_aud_token = _sign_hydra_token(
            priv_key,
            kid="hydra-k1",
            aud="https://wrong-aud.test",
            ext=valid_ext,
        )
        with pytest.raises(jwt.InvalidAudienceError):
            await verifier.verify_bearer(bad_aud_token)

        expired_token = _sign_hydra_token(
            priv_key,
            kid="hydra-k1",
            exp_offset_seconds=-30,
            ext=valid_ext,
        )
        with pytest.raises(jwt.ExpiredSignatureError):
            await verifier.verify_bearer(expired_token)

        missing_exp_token = _sign_hydra_token(
            priv_key,
            kid="hydra-k1",
            exp_offset_seconds=None,
            ext=valid_ext,
        )
        with pytest.raises(jwt.MissingRequiredClaimError):
            await verifier.verify_bearer(missing_exp_token)


async def test_oidc_jwks_caching_singleflight_and_kid_rotation() -> None:
    """同 kid 并发与重复校验仅拉取一次 JWKS；轮转新 kid 触发单次强制刷新，冷却期内防穿透。"""
    priv_k1, jwk_k1 = _generate_rsa_jwk("hydra-k1")
    priv_k2, jwk_k2 = _generate_rsa_jwk("hydra-k2")
    priv_unknown, _ = _generate_rsa_jwk("hydra-unknown")

    state: dict[str, Any] = {"keys": [jwk_k1], "fetches": 0}
    valid_ext = {"tenant_id": "100001", "account": "merchant_a", "category": "access_token"}

    async with _mock_jwks_client(state) as http_client:
        verifier = OIDCVerifier(
            _oidc_settings(),
            http_client=http_client,
            jwks_ttl_seconds=300.0,
            refresh_cooldown_seconds=10.0,
        )
        token_k1 = _sign_hydra_token(priv_k1, kid="hydra-k1", ext=valid_ext)

        # 并发校验同一 kid：Singleflight 锁保证只触发 1 次远端 JWKS 请求
        principals = await asyncio.gather(*(verifier.verify_bearer(token_k1) for _ in range(8)))
        assert all(p.blade_user_id == 123456789 for p in principals)
        assert state["fetches"] == 1

        # 后续重复校验继续命中缓存
        await verifier.verify_bearer(token_k1)
        assert state["fetches"] == 1

        # 服务端完成密钥轮转，新令牌携带 hydra-k2 -> 触发一次强制刷新并验签通过
        state["keys"] = [jwk_k2]
        token_k2 = _sign_hydra_token(priv_k2, kid="hydra-k2", ext=valid_ext)
        rotated = await verifier.verify_bearer(token_k2)
        assert rotated.blade_tenant_id == "100001"
        assert rotated.blade_user_id == 123456789
        assert state["fetches"] == 2

        # 轮转后同 kid 再次校验命中新缓存
        await verifier.verify_bearer(token_k2)
        assert state["fetches"] == 2

        # 冷却期内收到未知 kid：直接拒绝且不再向 JWKS 端点发起额外请求
        token_unknown = _sign_hydra_token(priv_unknown, kid="hydra-unknown", ext=valid_ext)
        with pytest.raises(ValueError, match="冷却期"):
            await verifier.verify_bearer(token_unknown)
        assert state["fetches"] == 2


async def test_model_gateway_reuses_injected_http_client(
    monkeypatch: pytest.MonkeyPatch,
    db_manager: DatabaseManager,
) -> None:
    """ModelGateway 必须直接复用注入的 httpx.AsyncClient，不得在请求路径新建客户端。"""
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": f"mock-reply-for-{body['model']}"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 40},
            },
        )

    shared_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    # 封禁构造新的 httpx.AsyncClient，确保 ModelGateway 仅复用注入实例
    def _forbid_new_async_client(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("ModelGateway 在已注入 http_client 时不应新建 httpx.AsyncClient")

    monkeypatch.setattr(httpx, "AsyncClient", _forbid_new_async_client)

    settings = Settings(
        app_env="test",
        hosted_llm_base_url="https://llm.example.test/v1",
        hosted_llm_api_key=SecretStr("sk-hosted-pool-test"),
        hosted_llm_default_model="deepseek-chat",
        hosted_llm_timeout_seconds=4.5,
    )
    gateway = ModelGateway(
        settings=settings,
        secret_box=SecretBox(settings.master_encryption_key.get_secret_value()),
        http_client=shared_client,
    )
    agent = Agent(
        id=1,
        workspace_id=1,
        name="pooled-agent",
        billing_mode="hosted",
        model_name="deepseek-chat",
    )

    try:
        async with db_manager.session_factory() as db:
            res1 = await gateway.complete(
                db,
                agent=agent,
                messages=[{"role": "user", "content": "第一次查询"}],
                timeout_seconds=3.0,
            )
            res2 = await gateway.complete(
                db,
                agent=agent,
                messages=[{"role": "user", "content": "第二次查询"}],
            )

        assert res1.content == "mock-reply-for-deepseek-chat"
        assert res1.provider_mode == "hosted"
        assert res1.prompt_tokens == 120
        assert res1.completion_tokens == 40
        assert res2.content == "mock-reply-for-deepseek-chat"
        assert len(captured_requests) == 2
        assert str(captured_requests[0].url) == "https://llm.example.test/v1/chat/completions"
        assert captured_requests[0].headers["authorization"] == "Bearer sk-hosted-pool-test"
        assert captured_requests[0].extensions["timeout"] == {
            "connect": 3.0,
            "read": 3.0,
            "write": 3.0,
            "pool": 3.0,
        }
        assert shared_client.is_closed is False
    finally:
        await shared_client.aclose()
