"""FastAPI 接口分层请求与强类型响应 Schema 包。"""

from __future__ import annotations

from apps.api.schemas.console import (
    AgentOut,
    ApiKeyCreatedOut,
    ByokKeyOut,
    CreateAgentRequest,
    CreateApiKeyRequest,
    CreateByokKeyRequest,
    CreateToolRequest,
    CreditsOut,
    DeleteResultOut,
    SubscriptionOut,
    ToolOut,
    WorkspaceMeOut,
)
from apps.api.schemas.fulfillment import (
    DisplayItemOut,
    EntitlementVersionOut,
    EntitlementVersionPageOut,
    FulfillmentResultOut,
    SubmitFulfillmentPayload,
)
from apps.api.schemas.health import LivenessOut, ReadinessOut
from apps.api.schemas.open_v1 import (
    AttachmentIn,
    ChatRequest,
    ChatResponse,
    HandoffOut,
    KnowledgeChunkIn,
    KnowledgeChunksResponse,
    MessageIn,
    OpenApiErrorDetail,
    OpenApiErrorResponse,
    ProductSyncItem,
    ProductSyncResponse,
    ToolCallLogOut,
)
from apps.api.schemas.webhooks import DouyinWebhookAckOut, DouyinWebhookPayload

__all__ = [
    "AgentOut",
    "ApiKeyCreatedOut",
    "AttachmentIn",
    "ByokKeyOut",
    "ChatRequest",
    "ChatResponse",
    "CreateAgentRequest",
    "CreateApiKeyRequest",
    "CreateByokKeyRequest",
    "CreateToolRequest",
    "CreditsOut",
    "DeleteResultOut",
    "DisplayItemOut",
    "DouyinWebhookAckOut",
    "DouyinWebhookPayload",
    "EntitlementVersionOut",
    "EntitlementVersionPageOut",
    "FulfillmentResultOut",
    "HandoffOut",
    "KnowledgeChunkIn",
    "KnowledgeChunksResponse",
    "LivenessOut",
    "MessageIn",
    "OpenApiErrorDetail",
    "OpenApiErrorResponse",
    "ProductSyncItem",
    "ProductSyncResponse",
    "ReadinessOut",
    "SubmitFulfillmentPayload",
    "SubscriptionOut",
    "ToolCallLogOut",
    "ToolOut",
    "WorkspaceMeOut",
]
