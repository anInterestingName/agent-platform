"""薄抽象 OpenAI 兼容模型网关：支持托管模式、BYOK 加密解密、超时保护与内置 Mock。"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

import httpx
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from core.db.models import Agent, ByokProviderKey
from core.errors import AppError, ErrorCode
from core.metrics import record_llm_request
from core.security.crypto import SecretBox
from core.security.url_guard import HostResolver, assert_safe_outbound_target

logger = structlog.get_logger(__name__)

DEFAULT_PROVIDER_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}


class ModelGatewayError(AppError):
    """模型网关调用失败（BYOK 失败绝不回退至平台托管密钥）。"""

    def __init__(self, code: ErrorCode | str, message: str | None = None) -> None:
        super().__init__(code, message, http_status=502)


@dataclass(frozen=True)
class ModelCompletionResult:
    """统一模型响应结构与用量明细。"""

    content: str
    model_name: str
    prompt_tokens: int
    completion_tokens: int
    credits_cost: int
    provider_mode: str  # hosted / byok / mock


def calculate_credits(prompt_tokens: int, completion_tokens: int) -> int:
    """将 Token 用量折算为平台点数（1 点约等于 100 Token，最小 1 点）。"""
    weighted = prompt_tokens + completion_tokens * 2
    return max(1, math.ceil(weighted / 100))


class ModelGateway:
    """统一模型调用网关，严格隔离托管密钥与客户 BYOK 密钥。"""

    def __init__(
        self,
        settings: Settings,
        secret_box: SecretBox,
        http_client: httpx.AsyncClient | None = None,
        *,
        dns_resolver: HostResolver | None = None,
    ) -> None:
        self._settings = settings
        self._secret_box = secret_box
        self._http_client = http_client
        self._dns_resolver = dns_resolver

    async def complete(
        self,
        db: AsyncSession,
        *,
        agent: Agent,
        messages: list[dict[str, str]],
        timeout_seconds: float | None = None,
    ) -> ModelCompletionResult:
        timeout = timeout_seconds or self._settings.hosted_llm_timeout_seconds
        model_name = agent.model_name or self._settings.hosted_llm_default_model
        start_ts = time.perf_counter()
        metric_mode = "byok" if agent.billing_mode == "byok" else "hosted"

        try:
            if agent.billing_mode == "byok":
                base_url, api_key = await self._resolve_byok_credentials(db, agent)
                if api_key.startswith("mock-"):
                    result = await self._mock_complete(messages, model_name=model_name, mode="byok")
                else:
                    result = await self._call_openai_compatible(
                        base_url=base_url,
                        api_key=api_key,
                        model_name=model_name,
                        messages=messages,
                        timeout_seconds=timeout,
                        mode="byok",
                    )
            else:
                # Hosted 模式：未配 HOSTED_LLM_API_KEY 时走内置 Mock 便于本地零依赖联调
                hosted_api_key = self._settings.hosted_llm_api_key.get_secret_value().strip()
                if not hosted_api_key:
                    metric_mode = "mock"
                    result = await self._mock_complete(messages, model_name=model_name, mode="mock")
                else:
                    result = await self._call_openai_compatible(
                        base_url=self._settings.hosted_llm_base_url,
                        api_key=hosted_api_key,
                        model_name=model_name,
                        messages=messages,
                        timeout_seconds=timeout,
                        mode="hosted",
                    )
        except ModelGatewayError as exc:
            status_label = "timeout" if exc.code == ErrorCode.MODEL_TIMEOUT.value else "error"
            record_llm_request(
                metric_mode,
                status_label,
                max(time.perf_counter() - start_ts, 0.0),
            )
            raise
        except Exception:
            record_llm_request(
                metric_mode,
                "error",
                max(time.perf_counter() - start_ts, 0.0),
            )
            raise

        record_llm_request(
            result.provider_mode,
            "ok",
            max(time.perf_counter() - start_ts, 0.0),
        )
        return result

    async def _resolve_byok_credentials(self, db: AsyncSession, agent: Agent) -> tuple[str, str]:
        if agent.byok_key_id is None:
            raise ModelGatewayError(ErrorCode.BYOK_KEY_MISSING)
        key_row = await db.get(ByokProviderKey, agent.byok_key_id)
        if (
            key_row is None
            or key_row.workspace_id != agent.workspace_id
            or key_row.status != 1
            or key_row.is_deleted != 0
        ):
            raise ModelGatewayError(ErrorCode.BYOK_KEY_INVALID)
        aad = f"ws:{agent.workspace_id}:byok:{key_row.provider}".encode()
        plaintext = self._secret_box.decrypt(key_row.key_ciphertext, key_row.key_nonce, aad=aad)
        base_url = key_row.base_url or DEFAULT_PROVIDER_BASE_URLS.get(
            key_row.provider, "https://api.openai.com/v1"
        )
        return base_url.rstrip("/"), plaintext

    async def _call_openai_compatible(
        self,
        *,
        base_url: str,
        api_key: str,
        model_name: str,
        messages: list[dict[str, str]],
        timeout_seconds: float,
        mode: str,
    ) -> ModelCompletionResult:
        url = f"{base_url.rstrip('/')}/chat/completions"
        if mode == "byok":
            await assert_safe_outbound_target(
                url,
                allow_http=self._settings.app_env in {"dev", "test"},
                allow_private=self._settings.allow_private_outbound_urls,
                resolver=self._dns_resolver,
            )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "temperature": 0.2,
        }
        try:
            if self._http_client is not None:
                resp = await self._http_client.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=timeout_seconds,
                    follow_redirects=False,
                )
            else:
                async with httpx.AsyncClient(
                    timeout=timeout_seconds, follow_redirects=False
                ) as client:
                    resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                code = "BYOK_PROVIDER_ERROR" if mode == "byok" else "HOSTED_PROVIDER_ERROR"
                logger.warning("model_provider_http_error", mode=mode, status=resp.status_code)
                raise ModelGatewayError(code, f"上游模型返回错误状态码 {resp.status_code}")
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            usage = data.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            return ModelCompletionResult(
                content=content,
                model_name=model_name,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                credits_cost=calculate_credits(prompt_tokens, completion_tokens),
                provider_mode=mode,
            )
        except TimeoutError as exc:
            raise ModelGatewayError("MODEL_TIMEOUT", "模型响应超时") from exc
        except httpx.TimeoutException as exc:
            raise ModelGatewayError("MODEL_TIMEOUT", "模型响应超时") from exc
        except ModelGatewayError:
            raise
        except Exception as exc:
            code = "BYOK_PROVIDER_ERROR" if mode == "byok" else "HOSTED_PROVIDER_ERROR"
            logger.error("model_gateway_unexpected_error", mode=mode, error_type=type(exc).__name__)
            raise ModelGatewayError(code, "调用模型服务失败") from exc

    async def _mock_complete(
        self,
        messages: list[dict[str, str]],
        *,
        model_name: str,
        mode: str,
    ) -> ModelCompletionResult:
        """零依赖本地/测试回退生成器：依据注入的知识上下文生成可读回复。"""
        user_text = ""
        system_text = ""
        for msg in messages:
            if msg["role"] == "system":
                system_text = msg["content"]
            elif msg["role"] == "user":
                user_text = msg["content"]

        # 仅提取实际注入的上下文分段（以换行开头），避免误截系统提示词中的说明文字
        snippets: list[str] = []
        for marker in ("【商品信息】", "【知识库参考】", "【业务工具返回】"):
            needle = f"\n{marker}\n"
            idx = system_text.rfind(needle)
            if idx != -1:
                section_body = system_text[idx + len(needle) :].split("\n\n", 1)[0]
                part = section_body[:240].splitlines()[:3]
                if part:
                    snippets.append(f"{marker} " + " ".join(p.strip() for p in part if p.strip()))

        if snippets:
            reply = f"您好，已为您核实相关信息：{'；'.join(snippets)}。如有其他问题请随时告诉我。"
        else:
            reply = (
                f"您好，已收到您的问题「{user_text[:40]}」。"
                "当前暂未检索到明确政策说明，建议您提供订单号或商品信息，我可以继续帮您核实。"
            )

        prompt_tokens = max(20, sum(len(m["content"]) for m in messages) // 2)
        completion_tokens = max(15, len(reply) // 2)
        return ModelCompletionResult(
            content=reply,
            model_name=model_name,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            credits_cost=calculate_credits(prompt_tokens, completion_tokens),
            provider_mode=mode,
        )
