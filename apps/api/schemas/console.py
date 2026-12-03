"""商家控制台（/console/*）请求与强类型响应 Schema。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class CreateByokKeyRequest(BaseModel):
    """新增客户自带大模型密钥请求。"""

    provider: str = Field(..., pattern="^(openai|deepseek|qwen|gemini|custom)$")
    base_url: str = Field(default="", max_length=256)
    api_key: str = Field(..., min_length=6, max_length=512)


class CreateAgentRequest(BaseModel):
    """创建 Agent 实例请求。"""

    template_type: str = Field(default="ecommerce_cs")
    name: str = Field(..., min_length=1, max_length=128)
    billing_mode: str = Field(default="hosted", pattern="^(hosted|byok)$")
    byok_key_id: int | None = None
    model_name: str = Field(default="deepseek-chat", max_length=64)
    config_json: dict[str, Any] = Field(default_factory=dict)


class CreateApiKeyRequest(BaseModel):
    """签发 Open API Key 请求。"""

    name: str = Field(..., min_length=1, max_length=64)
    allowed_agent_ids: list[int] = Field(default_factory=list)
    allowed_origins: list[str] = Field(default_factory=list, max_length=20)
    rpm_limit: int = Field(default=60, ge=1, le=6000)


class CreateToolRequest(BaseModel):
    """为 Agent 注册外部 HTTP Webhook 工具请求。"""

    name: str = Field(..., min_length=1, max_length=64)
    description: str = ""
    endpoint_url: str = Field(..., min_length=8, max_length=512)
    input_schema_json: dict[str, Any] = Field(default_factory=dict)
    signing_secret: str = Field(default="", max_length=256)
    timeout_ms: int = Field(default=3000, ge=500, le=10000)


class SubscriptionOut(BaseModel):
    """工作空间生效订阅条目（64 位雪花 ID 统一序列化为字符串）。"""

    id: str
    plan_kind: str
    version_id: str
    expires_at: str
    status: int


class CreditsOut(BaseModel):
    """工作空间平台托管点数余额。"""

    monthly_balance: int
    pack_balance: int


class WorkspaceMeOut(BaseModel):
    """当前商家工作空间概览响应。"""

    workspace_id: str
    name: str
    subscriptions: list[SubscriptionOut]
    credits: CreditsOut


class ByokKeyOut(BaseModel):
    """BYOK 密钥创建响应（仅输出脱敏掩码，绝不回显明文或密文）。"""

    id: str
    provider: str
    key_masked: str


class AgentOut(BaseModel):
    """Agent 摘要响应模型。"""

    id: str
    name: str
    template_type: str
    billing_mode: str
    model_name: str
    status: int = 1


class DeleteResultOut(BaseModel):
    """逻辑删除结果响应。"""

    id: str
    deleted: bool


class ApiKeyCreatedOut(BaseModel):
    """Open API Key 创建响应（仅创建时明文返回一次 api_key）。"""

    id: str
    name: str
    api_key: str
    key_prefix: str


class ToolOut(BaseModel):
    """外部 Webhook 工具注册响应（不含签名密钥）。"""

    id: str
    name: str
    endpoint_url: str
