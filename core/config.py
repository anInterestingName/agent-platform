"""应用配置管理，支持 .env 与环境变量覆盖，并在生产/预发环境执行 Fail-Fast 安全校验。"""

from __future__ import annotations

import base64
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PLACEHOLDER_MASTER_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
_PLACEHOLDER_BRIDGE_SECRET = "dev-fulfillment-bridge-secret-change-me"  # noqa: S105
_PLACEHOLDER_DOUYIN_SECRET = "dev-douyin-webhook-secret"  # noqa: S105
_MIN_PROD_SECRET_LEN = 24


class Settings(BaseSettings):
    """平台全局配置项。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["dev", "test", "staging", "prod"] = "dev"
    app_debug: bool = True
    app_host: str = "0.0.0.0"  # noqa: S104
    app_port: int = 8088
    log_level: str = "INFO"

    # 边缘安全与运维开关（CORS 为空时不挂载应用层 CORSMiddleware，避免与上游网关冲突）
    cors_allowed_origins: list[str] = Field(default_factory=list)
    max_request_body_bytes: int = Field(default=2 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    allow_private_outbound_urls: bool = False
    allow_insecure_oidc_http: bool = False
    enable_docs_in_prod: bool = False
    enable_metrics: bool = True
    snowflake_node_id: int | None = Field(default=None, ge=0, le=1023)

    # PostgreSQL 16 (支持 pgvector) 与异步连接池配置
    database_url: str = "postgresql+asyncpg://agent:agent_dev_pwd@localhost:5432/agent_platform"
    db_pool_size: int = Field(default=10, ge=1, le=200)
    db_max_overflow: int = Field(default=20, ge=0, le=500)
    db_pool_recycle_seconds: int = Field(default=1800, ge=30)
    db_pool_timeout_seconds: int = Field(default=30, ge=1, le=300)

    redis_url: str = "redis://localhost:6379/0"

    # 32 字节 URL-safe Base64 主加密密钥（用于加密 BYOK Key 与渠道 OAuth Token）
    master_encryption_key: SecretStr = Field(default=SecretStr(_PLACEHOLDER_MASTER_KEY))

    # go-blade Go Fulfillment Bridge 内网调用验签密钥
    fulfillment_bridge_secret: SecretStr = Field(default=SecretStr(_PLACEHOLDER_BRIDGE_SECRET))
    fulfillment_timestamp_tolerance_seconds: int = Field(default=300, ge=10, le=3600)

    # Ory Hydra OIDC 统一登录校验配置
    oidc_issuer: str = "http://localhost:4444"
    oidc_jwks_url: str = "http://localhost:4444/.well-known/jwks.json"
    oidc_audience: str = "agent-platform"
    oidc_dev_bypass: bool = True

    # 平台托管模型网关配置（OpenAI 兼容协议；api_key 为空时走内置 Mock 便于本地开发联调）
    hosted_llm_base_url: str = "https://api.deepseek.com/v1"
    hosted_llm_api_key: SecretStr = Field(default=SecretStr(""))
    hosted_llm_default_model: str = "deepseek-chat"
    hosted_llm_timeout_seconds: float = Field(default=6.0, gt=0.5, le=60.0)

    # 抖店开放平台配置
    douyin_app_key: str = ""
    douyin_app_secret: SecretStr = Field(default=SecretStr(""))
    douyin_webhook_secret: SecretStr = Field(default=SecretStr(_PLACEHOLDER_DOUYIN_SECRET))

    # Langfuse 可观测（可选预留扩展）
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = Field(default=SecretStr(""))

    @model_validator(mode="after")
    def _validate_security_invariants(self) -> Settings:
        """校验主密钥合法性，并在 staging/prod 环境拒绝任何危险开发默认值。"""
        master_raw = self.master_encryption_key.get_secret_value().strip()
        try:
            decoded_key = base64.urlsafe_b64decode(master_raw.encode("ascii"))
        except Exception as exc:
            raise ValueError("MASTER_ENCRYPTION_KEY 必须为合法 URL-safe Base64 编码") from exc
        if len(decoded_key) != 32:
            raise ValueError("MASTER_ENCRYPTION_KEY 解码后必须为 32 字节（AES-256）")

        if self.app_env not in {"staging", "prod"}:
            return self

        errors: list[str] = []
        if self.oidc_dev_bypass:
            errors.append("staging/prod 环境禁止启用 OIDC_DEV_BYPASS=true")
        if self.app_debug:
            errors.append("staging/prod 环境禁止启用 APP_DEBUG=true")
        if self.allow_private_outbound_urls:
            errors.append("staging/prod 环境禁止启用 ALLOW_PRIVATE_OUTBOUND_URLS=true")
        if master_raw == _PLACEHOLDER_MASTER_KEY or decoded_key == b"\x00" * 32:
            errors.append("staging/prod 环境禁止使用占位全零 MASTER_ENCRYPTION_KEY")

        bridge_secret = self.fulfillment_bridge_secret.get_secret_value().strip()
        if bridge_secret == _PLACEHOLDER_BRIDGE_SECRET or len(bridge_secret) < _MIN_PROD_SECRET_LEN:
            errors.append(
                f"staging/prod 环境必须配置非占位且长度至少 {_MIN_PROD_SECRET_LEN} 的 "
                "FULFILLMENT_BRIDGE_SECRET"
            )

        douyin_secret = self.douyin_webhook_secret.get_secret_value().strip()
        if douyin_secret == _PLACEHOLDER_DOUYIN_SECRET or len(douyin_secret) < _MIN_PROD_SECRET_LEN:
            errors.append(
                f"staging/prod 环境必须配置非占位且长度至少 {_MIN_PROD_SECRET_LEN} 的 "
                "DOUYIN_WEBHOOK_SECRET"
            )

        if not self.oidc_issuer.strip() or not self.oidc_jwks_url.strip():
            errors.append("staging/prod 环境必须配置 OIDC_ISSUER 与 OIDC_JWKS_URL")
        elif not self.allow_insecure_oidc_http:
            if not self.oidc_issuer.startswith("https://"):
                errors.append("staging/prod 环境要求 OIDC_ISSUER 使用 https://")
            if not self.oidc_jwks_url.startswith("https://"):
                errors.append("staging/prod 环境要求 OIDC_JWKS_URL 使用 https://")

        if errors:
            raise ValueError("生产安全配置校验未通过: " + "; ".join(errors))
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取进程内缓存的全局配置。"""
    return Settings()
