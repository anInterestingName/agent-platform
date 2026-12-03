"""对外可交付标准 Open API v1（支持同步对话、SSE 流式对话、商品同步与知识写入）。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Body
from fastapi.responses import StreamingResponse

from apps.api.deps import ApiKeyDep, ContainerDep, DbSession
from apps.api.schemas.open_v1 import (
    ChatRequest,
    ChatResponse,
    HandoffOut,
    KnowledgeChunkIn,
    KnowledgeChunksResponse,
    OpenApiErrorResponse,
    ProductSyncItem,
    ProductSyncResponse,
    ToolCallLogOut,
)
from channels.openapi import OpenAPIChannelAdapter
from core.errors import DEFAULT_ERROR_MESSAGES, AppError, ErrorCode
from core.knowledge.service import (
    KnowledgeChunkPayload,
    ProductSyncPayload,
)
from core.knowledge.service import (
    add_knowledge_chunks as add_knowledge_chunks_service,
)
from core.knowledge.service import (
    sync_products as sync_products_service,
)
from core.tenancy.service import load_active_agent, load_authorized_agent

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/v1", tags=["open-api-v1"])
_adapter = OpenAPIChannelAdapter()

_COMMON_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": OpenApiErrorResponse, "description": "API Key 缺失或无效"},
    403: {"model": OpenApiErrorResponse, "description": "Origin 或 Agent 权限受限"},
    429: {"model": OpenApiErrorResponse, "description": "触发 API Key RPM 限流"},
}

_CHAT_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": (
            "同步模式返回 ChatResponse JSON；stream=true 时返回 text/event-stream SSE 事件流"
        ),
        "content": {
            "text/event-stream": {
                "schema": {"type": "string"},
                "example": (
                    'event: status\ndata: {"stage": "analyzing", "detail": "正在分析..."}\n\n'
                    'event: delta\ndata: {"text": "您好，请问有什么可以帮您？"}\n\n'
                    'event: done\ndata: {"conversation_id": "1", "message_id": "2"}\n\n'
                ),
            }
        },
    },
    401: {"model": OpenApiErrorResponse, "description": "API Key 缺失或无效"},
    402: {"model": OpenApiErrorResponse, "description": "托管点数不足或 BYOK 订阅/密钥不可用"},
    403: {"model": OpenApiErrorResponse, "description": "Origin 或 Agent 权限受限"},
    404: {"model": OpenApiErrorResponse, "description": "Agent 不存在或已停用"},
    429: {"model": OpenApiErrorResponse, "description": "触发 API Key RPM 限流"},
}


@router.post(
    "/agents/{agent_id}/chat",
    response_model=ChatResponse,
    responses=_CHAT_RESPONSES,
)
async def chat_with_agent(
    agent_id: int,
    req: ChatRequest,
    principal: ApiKeyDep,
    db: DbSession,
    container: ContainerDep,
) -> ChatResponse | StreamingResponse:
    """开发者标准对话端点，支持同步 JSON 与标准 SSE 事件流。"""
    agent = await load_authorized_agent(db, principal, agent_id=agent_id)
    try:
        runner = container.registry.get(agent.template_type)
    except KeyError as exc:
        raise AppError(
            ErrorCode.TEMPLATE_UNSUPPORTED,
            f"不支持的模板类型: {agent.template_type}",
            http_status=400,
        ) from exc

    chat_input = _adapter.parse_inbound(
        workspace_id=principal.workspace_id,
        agent_id=agent.id,
        payload=req.model_dump(),
        reply_mode=req.reply_mode,
    )

    if req.stream:
        stream_agent_id = agent.id
        stream_workspace_id = principal.workspace_id

        async def event_stream() -> AsyncIterator[str]:
            # SSE 长连接不捕获外层路由 Session，改在流生命周期内独立申请会话并在结束/异常时释放
            async with container.db_manager.session_factory() as stream_db:
                try:
                    stream_agent = await load_active_agent(
                        stream_db,
                        workspace_id=stream_workspace_id,
                        agent_id=stream_agent_id,
                    )
                    async for ev in runner.stream(stream_db, stream_agent, chat_input):
                        data_str = json.dumps(ev.data, ensure_ascii=False)
                        yield f"event: {ev.event}\ndata: {data_str}\n\n"
                except AppError as exc:
                    await stream_db.rollback()
                    err_str = json.dumps(
                        {"code": exc.code, "message": exc.message}, ensure_ascii=False
                    )
                    yield f"event: error\ndata: {err_str}\n\n"
                except Exception:
                    await stream_db.rollback()
                    logger.exception("sse_stream_unhandled_error", agent_id=stream_agent_id)
                    err_str = json.dumps(
                        {
                            "code": ErrorCode.INTERNAL_ERROR.value,
                            "message": DEFAULT_ERROR_MESSAGES[ErrorCode.INTERNAL_ERROR],
                        },
                        ensure_ascii=False,
                    )
                    yield f"event: error\ndata: {err_str}\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    result = await runner.run(db, agent, chat_input)
    return ChatResponse(
        conversation_id=str(result.conversation_id),
        message_id=str(result.message_id),
        trace_id=result.trace_id,
        reply=result.reply_text,
        delivery_action=result.delivery_action,
        billing_mode=result.billing_mode,
        credits_used=result.credits_used,
        emotion_state=result.emotion_state,
        handoff=HandoffOut(
            required=result.handoff_required,
            reason=result.handoff_reason,
            summary=result.handoff_summary,
        ),
        guardrail_hit=result.guardrail_hit,
        degraded_code=result.degraded_code,
        tool_calls=[
            ToolCallLogOut(
                name=str(tc.get("name", "")),
                success=bool(tc.get("success", False)),
                error=str(tc.get("error", "")),
            )
            for tc in result.tool_calls
        ],
    )


@router.post(
    "/products/sync",
    response_model=ProductSyncResponse,
    responses=_COMMON_ERROR_RESPONSES,
)
async def sync_products(
    items: Annotated[list[ProductSyncItem], Body(min_length=1, max_length=100)],
    principal: ApiKeyDep,
    db: DbSession,
) -> ProductSyncResponse:
    """供外部商城/自家 go-blade 通过 API 批量增量同步结构化商品（单次最多 100 条）。"""
    payloads = [
        ProductSyncPayload(
            external_product_id=item.external_product_id,
            title=item.title,
            skus=item.skus,
            selling_points=item.selling_points,
            policy_notes=item.policy_notes,
        )
        for item in items
    ]
    synced = await sync_products_service(db, workspace_id=principal.workspace_id, items=payloads)
    return ProductSyncResponse(synced=synced)


@router.post(
    "/knowledge/chunks",
    response_model=KnowledgeChunksResponse,
    responses=_COMMON_ERROR_RESPONSES,
)
async def add_knowledge_chunks(
    items: Annotated[list[KnowledgeChunkIn], Body(min_length=1, max_length=100)],
    principal: ApiKeyDep,
    db: DbSession,
) -> KnowledgeChunksResponse:
    """向当前工作空间知识库批量写入分片（单次最多 100 条）。"""
    payloads = [
        KnowledgeChunkPayload(
            kb_id=item.kb_id,
            doc_id=item.doc_id,
            content=item.content,
            metadata=item.metadata,
        )
        for item in items
    ]
    inserted = await add_knowledge_chunks_service(
        db,
        workspace_id=principal.workspace_id,
        items=payloads,
    )
    return KnowledgeChunksResponse(inserted=inserted)
