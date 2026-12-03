"""ARQ 异步任务定义（抖店飞鸽消息消费、知识库向量化、店铺 OAuth Token 定时续期）。"""

from __future__ import annotations

from typing import Any

import httpx
import structlog
from sqlalchemy import select

from apps.runtime import (
    RuntimeBundle,
    build_runtime_bundle,
    close_runtime_bundle,
    init_runtime_snowflake,
)
from channels.douyin_feige import DouyinFeigeAdapter
from core.config import Settings, get_settings
from core.db.base import DatabaseManager
from core.db.models import Agent, ChannelBinding
from core.logging import configure_logging
from core.runtime.registry import BaseAgentRunner

logger = structlog.get_logger(__name__)
_douyin_adapter = DouyinFeigeAdapter()


async def process_douyin_feige_message(
    ctx: dict[str, Any], payload: dict[str, Any]
) -> dict[str, Any]:
    """消费抖店飞鸽消息事件：解析店铺与卡片上下文 -> 执行电商客服 Agent -> 输出回传动作。"""
    db_manager: DatabaseManager = ctx["db_manager"]
    runner: BaseAgentRunner = ctx["cs_runner"]
    shop_id = str(payload.get("shop_id") or "")

    async with db_manager.session_factory() as db:
        try:
            stmt = select(ChannelBinding).where(
                ChannelBinding.channel_type == "douyin_feige",
                ChannelBinding.external_shop_id == shop_id,
                ChannelBinding.status == 1,
                ChannelBinding.is_deleted == 0,
            )
            binding = (await db.execute(stmt)).scalar_one_or_none()
            if binding is None:
                logger.warning("douyin_shop_binding_not_found", shop_id=shop_id)
                return {"status": "ignored", "reason": "shop_not_bound"}

            agent = await db.get(Agent, binding.agent_id)
            if agent is None or agent.status != 1 or agent.is_deleted != 0:
                return {"status": "ignored", "reason": "agent_inactive"}

            chat_input = _douyin_adapter.parse_inbound(
                workspace_id=binding.workspace_id,
                agent_id=agent.id,
                payload=payload,
                reply_mode=binding.reply_mode,
            )
            result = await runner.run(db, agent, chat_input)
            outbound = _douyin_adapter.format_outbound(result, chat_input.external_conv_id)
            logger.info(
                "douyin_message_processed",
                shop_id=shop_id,
                action=outbound.action_type,
                trace_id=result.trace_id,
            )
            # Phase 3 在此处调用抖店飞鸽官方发送/推草稿/转人工 HTTP API
            return {"status": "ok", "action": outbound.action_type, "trace_id": result.trace_id}
        except Exception:
            await db.rollback()
            raise


async def refresh_expiring_douyin_tokens(ctx: dict[str, Any]) -> dict[str, int]:
    """定时检查即将过期的抖店 OAuth Token 并自动续期（Phase 3 接入正式刷新接口）。"""
    logger.info("douyin_token_refresh_tick")
    return {"refreshed": 0}


async def startup(ctx: dict[str, Any]) -> None:
    """初始化 Worker 结构化脱敏日志、雪花节点与共享运行时依赖容器。"""
    settings: Settings = ctx.get("settings") or get_settings()
    configure_logging(settings.log_level, app_env=settings.app_env)
    await init_runtime_snowflake(settings, service_name="agent-platform-worker")

    bundle = build_runtime_bundle(
        settings,
        db_manager=ctx.get("db_manager"),
        queue=ctx.get("queue"),
        model_gateway=ctx.get("model_gateway"),
        tool_executor=ctx.get("tool_executor"),
        http_client=ctx.get("http_client"),
        oidc_verifier=ctx.get("oidc_verifier"),
        rate_limiter=ctx.get("rate_limiter"),
    )
    ctx["runtime_bundle"] = bundle
    ctx["http_client"] = bundle.http_client
    ctx["db_manager"] = bundle.db_manager
    ctx["registry"] = bundle.registry
    ctx["cs_runner"] = bundle.registry.get("ecommerce_cs")


async def shutdown(ctx: dict[str, Any]) -> None:
    """停机释放 Worker 拥有的运行时资源，不关闭外部注入依赖。"""
    bundle: RuntimeBundle | None = ctx.get("runtime_bundle")
    if bundle is not None:
        await close_runtime_bundle(bundle)
        return

    http_client: httpx.AsyncClient | None = ctx.get("http_client")
    if http_client is not None:
        await http_client.aclose()
    db_manager: DatabaseManager | None = ctx.get("db_manager")
    if db_manager is not None:
        await db_manager.dispose()
