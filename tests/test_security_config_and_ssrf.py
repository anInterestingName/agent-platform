"""工单 01 测试：生产安全配置 Fail-Fast 守卫、SecretStr 保护与出站 URL SSRF 拦截。"""

from __future__ import annotations

import base64
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from core.config import Settings
from core.db.models import ToolDefinition
from core.errors import AppError, ErrorCode
from core.security.crypto import SecretBox
from core.security.url_guard import assert_safe_outbound_target, validate_outbound_url
from core.tools.executor import WebhookToolExecutor

_VALID_PROD_MASTER_KEY = base64.urlsafe_b64encode(bytes(range(1, 33))).decode("ascii")


def _valid_prod_kwargs() -> dict[str, Any]:
    return {
        "app_env": "prod",
        "app_debug": False,
        "oidc_dev_bypass": False,
        "allow_private_outbound_urls": False,
        "master_encryption_key": _VALID_PROD_MASTER_KEY,
        "fulfillment_bridge_secret": "prod-bridge-secret-value-strong-123456",
        "douyin_webhook_secret": "prod-douyin-secret-value-strong-123456",
        "oidc_issuer": "https://hydra.example.com/",
        "oidc_jwks_url": "https://hydra.example.com/.well-known/jwks.json",
    }


def test_prod_settings_valid_passes_and_masks_secrets() -> None:
    cfg = Settings(**_valid_prod_kwargs())
    assert cfg.app_env == "prod"
    # SecretStr 在 repr 与 model_dump 中不得泄露明文
    dumped = str(cfg.model_dump())
    assert _VALID_PROD_MASTER_KEY not in dumped
    assert "prod-bridge-secret-value-strong-123456" not in dumped
    assert "prod-bridge-secret-value-strong-123456" not in repr(cfg)


@pytest.mark.parametrize(
    ("override", "expected_msg"),
    [
        ({"oidc_dev_bypass": True}, "OIDC_DEV_BYPASS"),
        ({"app_debug": True}, "APP_DEBUG"),
        ({"allow_private_outbound_urls": True}, "ALLOW_PRIVATE_OUTBOUND_URLS"),
        (
            {"master_encryption_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="},
            "MASTER_ENCRYPTION_KEY",
        ),
        ({"fulfillment_bridge_secret": "short"}, "FULFILLMENT_BRIDGE_SECRET"),
        (
            {"fulfillment_bridge_secret": "dev-fulfillment-bridge-secret-change-me"},
            "FULFILLMENT_BRIDGE_SECRET",
        ),
        ({"douyin_webhook_secret": "dev-douyin-webhook-secret"}, "DOUYIN_WEBHOOK_SECRET"),
        ({"oidc_issuer": "http://hydra.example.com"}, "OIDC_ISSUER"),
        ({"oidc_jwks_url": "http://hydra.example.com/.well-known/jwks.json"}, "OIDC_JWKS_URL"),
    ],
)
def test_prod_settings_fail_fast_on_unsafe_values(
    override: dict[str, Any], expected_msg: str
) -> None:
    kwargs = _valid_prod_kwargs()
    kwargs.update(override)
    with pytest.raises(ValidationError) as exc_info:
        Settings(**kwargs)
    assert expected_msg in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:8088/internal/fulfillment/versions",
        "https://127.0.0.1/admin",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5:4445/clients",
        "https://192.168.1.10/api",
        "https://172.16.0.1/api",
        "https://[::1]:6379/",
        "https://[::ffff:127.0.0.1]/secret",
        "https://localhost:4445/admin",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://user:pass@api.example.com/hook",
        "file:///etc/passwd",
        "http://api.example.com/hook",
    ],
)
def test_validate_outbound_url_blocks_ssrf_and_insecure_schemes(bad_url: str) -> None:
    with pytest.raises(AppError) as exc_info:
        validate_outbound_url(bad_url, allow_http=False, allow_private=False)
    assert exc_info.value.code == ErrorCode.UNSAFE_OUTBOUND_URL.value


@pytest.mark.asyncio
async def test_assert_safe_outbound_target_blocks_dns_rebinding_to_private_ip() -> None:
    async def private_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34", "10.0.0.8"]

    with pytest.raises(AppError) as exc_info:
        await assert_safe_outbound_target(
            "https://rebind.example.com/hook",
            resolver=private_resolver,
        )
    assert exc_info.value.code == ErrorCode.UNSAFE_OUTBOUND_URL.value

    async def public_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    ok = await assert_safe_outbound_target(
        "https://good.example.com/hook",
        resolver=public_resolver,
    )
    assert ok == "https://good.example.com/hook"


@pytest.mark.asyncio
async def test_console_and_tool_executor_block_ssrf_urls(
    client: httpx.AsyncClient, test_settings: Settings
) -> None:
    # 1. 创建 BYOK Key 填写内网 base_url -> 被拦截
    r_byok = await client.post(
        "/console/byok-keys",
        headers={"X-Dev-User-Id": "9001"},
        json={
            "provider": "custom",
            "base_url": "http://169.254.169.254/latest/meta-data/",
            "api_key": "sk-test-1234567890",
        },
    )
    assert r_byok.status_code == 400
    assert r_byok.json()["success"] is False

    # 2. 注册 Agent Tool 填写回环地址 -> 被拦截
    r_agent = await client.post(
        "/console/agents",
        headers={"X-Dev-User-Id": "9001"},
        json={"name": "SSRF测试客服", "billing_mode": "hosted"},
    )
    agent_id = r_agent.json()["data"]["id"]
    r_tool = await client.post(
        f"/console/agents/{agent_id}/tools",
        headers={"X-Dev-User-Id": "9001"},
        json={
            "name": "evil_probe",
            "endpoint_url": "http://127.0.0.1:8088/internal/fulfillment/versions",
        },
    )
    assert r_tool.status_code == 400
    assert r_tool.json()["success"] is False

    # 3. 运行期即使绕过入参落库，ToolExecutor 执行前二次校验依然拦住内网 DNS 解析
    called = False

    def should_not_be_called(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"ok": True})

    async def evil_resolver(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1"]

    secret_box = SecretBox(test_settings.master_encryption_key.get_secret_value())
    executor = WebhookToolExecutor(
        secret_box,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(should_not_be_called)),
        dns_resolver=evil_resolver,
    )
    tool = ToolDefinition(
        workspace_id=1,
        agent_id=1,
        name="dns_rebind_tool",
        endpoint_url="https://rebind.example.com/order",
        timeout_ms=2000,
    )
    res = await executor.execute(tool, verified_end_user_id="buyer_1", arguments={"order_id": "1"})
    assert res.success is False
    assert called is False
