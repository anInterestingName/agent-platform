"""商家自定义 HTTP Webhook 工具执行器（硬注入 end_user_id 防越权 + HMAC 签名）。"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import ToolDefinition
from core.errors import AppError
from core.security.crypto import SecretBox, sign_hmac_sha256
from core.security.url_guard import HostResolver, assert_safe_outbound_target

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ToolExecutionResult:
    """工具调用标准化返回值。"""

    tool_name: str
    success: bool
    data: dict[str, Any] | None = None
    error: str = ""


class WebhookToolExecutor:
    """安全调用外部业务查询 API（自家 go-blade 商城与第三方客户共用此协议）。"""

    def __init__(
        self,
        secret_box: SecretBox,
        http_client: httpx.AsyncClient | None = None,
        *,
        allow_http_outbound: bool = False,
        allow_private_outbound: bool = False,
        dns_resolver: HostResolver | None = None,
    ) -> None:
        self._secret_box = secret_box
        self._http_client = http_client
        self._allow_http_outbound = allow_http_outbound
        self._allow_private_outbound = allow_private_outbound
        self._dns_resolver = dns_resolver

    async def list_agent_tools(
        self, db: AsyncSession, *, workspace_id: int, agent_id: int
    ) -> list[ToolDefinition]:
        stmt = select(ToolDefinition).where(
            ToolDefinition.workspace_id == workspace_id,
            ToolDefinition.agent_id == agent_id,
            ToolDefinition.status == 1,
            ToolDefinition.is_deleted == 0,
        )
        return list((await db.execute(stmt)).scalars().all())

    async def execute(
        self,
        tool: ToolDefinition,
        *,
        verified_end_user_id: str,
        arguments: dict[str, Any],
    ) -> ToolExecutionResult:
        """执行外部 HTTP Tool：强制清除模型可能伪造的身份入参，仅通过 Header 透传已验证用户身份。"""
        safe_args = {
            k: v
            for k, v in arguments.items()
            if k.lower() not in {"end_user_id", "user_id", "buyer_id", "tenant_id"}
        }
        body_bytes = json.dumps(safe_args, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        timestamp = str(int(time.time()))

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-Agent-Timestamp": timestamp,
            "X-End-User-Id": verified_end_user_id,
            "X-Workspace-Id": str(tool.workspace_id),
            "X-Tool-Name": tool.name,
        }

        if tool.secret_ciphertext and tool.secret_nonce:
            aad = f"ws:{tool.workspace_id}:tool:{tool.name}".encode()
            secret = self._secret_box.decrypt(tool.secret_ciphertext, tool.secret_nonce, aad=aad)
            headers["X-Agent-Signature"] = sign_hmac_sha256(
                secret, timestamp, body_bytes, extra=verified_end_user_id
            )

        try:
            safe_url = await assert_safe_outbound_target(
                tool.endpoint_url,
                allow_http=self._allow_http_outbound,
                allow_private=self._allow_private_outbound,
                resolver=self._dns_resolver,
            )
        except AppError as exc:
            logger.warning("webhook_tool_unsafe_url", tool=tool.name, code=exc.code)
            return ToolExecutionResult(tool_name=tool.name, success=False, error=exc.message)

        timeout_sec = max(0.5, min(10.0, tool.timeout_ms / 1000.0))
        try:
            if self._http_client is not None:
                resp = await self._http_client.post(
                    safe_url,
                    content=body_bytes,
                    headers=headers,
                    timeout=timeout_sec,
                    follow_redirects=False,
                )
            else:
                async with httpx.AsyncClient(timeout=timeout_sec, follow_redirects=False) as client:
                    resp = await client.post(safe_url, content=body_bytes, headers=headers)

            if resp.status_code >= 400:
                logger.warning("webhook_tool_http_error", tool=tool.name, status=resp.status_code)
                return ToolExecutionResult(
                    tool_name=tool.name,
                    success=False,
                    error=f"外部工具返回状态码 {resp.status_code}",
                )
            return ToolExecutionResult(tool_name=tool.name, success=True, data=resp.json())
        except Exception as exc:
            logger.warning("webhook_tool_exception", tool=tool.name, error_type=type(exc).__name__)
            return ToolExecutionResult(
                tool_name=tool.name, success=False, error="外部工具调用超时或不可用"
            )
