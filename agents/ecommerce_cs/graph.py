"""电商客服 Agent 状态流转引擎。

LangGraph 兼容分层：情绪评估 -> 双模计费闸门 -> 检索与工具 -> 模型生成 -> 合规硬护栏 -> 结算。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agents.ecommerce_cs.prompts import build_messages
from core.billing.service import BillingBlockedError, BillingService
from core.db.models import Agent, Conversation, GuardrailEvent, Message, utc_now
from core.guardrails.ecommerce import EcommerceGuardrail
from core.knowledge.retriever import KnowledgeRetriever
from core.metrics import record_guardrail_hit
from core.model_gateway.gateway import ModelGateway, ModelGatewayError
from core.runtime.registry import BaseAgentRunner
from core.runtime.types import ChatInput, ChatResult, StreamEvent
from core.tools.executor import WebhookToolExecutor


class EcommerceCSAgentRunner(BaseAgentRunner):
    """1 号垂直样板：电商客服 Agent 执行器。"""

    template_type = "ecommerce_cs"

    def __init__(
        self,
        *,
        billing: BillingService,
        model_gateway: ModelGateway,
        retriever: KnowledgeRetriever,
        tool_executor: WebhookToolExecutor,
        guardrail: EcommerceGuardrail,
    ) -> None:
        self._billing = billing
        self._model_gateway = model_gateway
        self._retriever = retriever
        self._tool_executor = tool_executor
        self._guardrail = guardrail

    async def run(self, db: AsyncSession, agent: Agent, inp: ChatInput) -> ChatResult:
        trace_id = f"tr_{uuid.uuid4().hex[:16]}"
        cfg = agent.config_json or {}
        conv = await self._get_or_create_conversation(db, agent, inp)

        # 1. 落库用户输入消息
        user_msg = Message(
            workspace_id=agent.workspace_id,
            conversation_id=conv.id,
            external_msg_id=inp.external_msg_id,
            role="user",
            content_text=inp.text,
            attachments_json=[a.to_dict() for a in inp.attachments],
            trace_id=trace_id,
        )
        db.add(user_msg)
        await db.flush()

        # 2. 轻量情绪与高危投诉评估 + 多轮负面累计
        assessment = self._guardrail.assess_input(inp.text)
        conv.emotion_state = assessment.emotion
        conv.negative_streak = (conv.negative_streak + 1) if assessment.is_negative else 0
        conv.last_message_at = utc_now()

        neg_threshold = int(cfg.get("handoff_negative_streak", 2))
        if (
            assessment.explicit_handoff
            or assessment.escalation_risk == "high"
            or conv.negative_streak >= neg_threshold
        ):
            reason = assessment.reason or f"连续 {conv.negative_streak} 轮负面情绪累计触发升级"
            summary = (
                f"用户({inp.end_user_id})渠道[{inp.channel_type}]触发转人工；"
                f"情绪={conv.emotion_state}，连续负面轮次={conv.negative_streak}，"
                f"原因={reason}，最近消息：「{inp.text[:80]}」"
            )
            conv.mode = "human"
            record_guardrail_hit("EMOTION_OR_EXPLICIT_HANDOFF")
            db.add(
                GuardrailEvent(
                    workspace_id=agent.workspace_id,
                    conversation_id=conv.id,
                    rule_code="EMOTION_OR_EXPLICIT_HANDOFF",
                    action_taken="handoff",
                    detail=summary,
                )
            )
            reply_text = "您好，我已为您整理好问题摘要，正在优先为您转接人工专属客服，请稍候。"
            bot_msg = Message(
                workspace_id=agent.workspace_id,
                conversation_id=conv.id,
                role="assistant",
                content_text=reply_text,
                guardrail_hit="EMOTION_OR_EXPLICIT_HANDOFF",
                trace_id=trace_id,
            )
            db.add(bot_msg)
            await db.commit()
            await db.refresh(bot_msg)
            return ChatResult(
                conversation_id=conv.id,
                message_id=bot_msg.id,
                trace_id=trace_id,
                reply_text=reply_text,
                delivery_action="handoff",
                billing_mode=agent.billing_mode,
                credits_used=0,
                emotion_state=conv.emotion_state,
                handoff_required=True,
                handoff_reason=reason,
                handoff_summary=summary,
                guardrail_hit="EMOTION_OR_EXPLICIT_HANDOFF",
            )

        # 3. 双模计费闸门校验（Hosted 点数不足支持按配置优雅降级，BYOK 过期/无密钥直接拦截）
        try:
            await self._billing.assert_can_execute(db, agent)
        except BillingBlockedError as exc:
            degrade_enabled = bool(cfg.get("degrade_on_quota_exhausted", True))
            if exc.code == "HOSTED_CREDITS_EXHAUSTED" and degrade_enabled:
                reply_text = "您好，当前智能客服排队较多，已为您转入人工客服处理，请稍候。"
                conv.mode = "human"
                bot_msg = Message(
                    workspace_id=agent.workspace_id,
                    conversation_id=conv.id,
                    role="assistant",
                    content_text=reply_text,
                    guardrail_hit="HOSTED_CREDITS_EXHAUSTED_DEGRADE",
                    trace_id=trace_id,
                )
                db.add(bot_msg)
                await db.commit()
                await db.refresh(bot_msg)
                return ChatResult(
                    conversation_id=conv.id,
                    message_id=bot_msg.id,
                    trace_id=trace_id,
                    reply_text=reply_text,
                    delivery_action="handoff",
                    billing_mode=agent.billing_mode,
                    credits_used=0,
                    emotion_state=conv.emotion_state,
                    handoff_required=True,
                    handoff_reason="托管点数耗尽自动降级转人工",
                    handoff_summary=f"托管点数耗尽降级；最近消息：「{inp.text[:80]}」",
                    degraded_code=exc.code,
                )
            await db.rollback()
            raise

        # 4. 结构化商品与知识库检索
        product_ids = [a.product_id for a in inp.attachments if a.product_id]
        retrieved = await self._retriever.retrieve(
            db,
            workspace_id=agent.workspace_id,
            query=inp.text,
            product_ids=product_ids or None,
        )

        # 5. 匹配并安全执行外部业务 Webhook 工具（例如查订单/查物流/查订阅）
        tool_calls_log: list[dict[str, Any]] = []
        tool_context_lines: list[str] = []
        order_ids = [a.order_id for a in inp.attachments if a.order_id]
        if order_ids or any(
            k in inp.text for k in ("订单", "物流", "发货", "套餐", "流量", "订阅")
        ):
            tools = await self._tool_executor.list_agent_tools(
                db, workspace_id=agent.workspace_id, agent_id=agent.id
            )
            for tool in tools[:2]:
                tool_args: dict[str, Any] = {"query": inp.text}
                if order_ids:
                    tool_args["order_id"] = order_ids[0]
                t_res = await self._tool_executor.execute(
                    tool, verified_end_user_id=inp.end_user_id, arguments=tool_args
                )
                tool_calls_log.append(
                    {
                        "name": t_res.tool_name,
                        "success": t_res.success,
                        "error": t_res.error,
                    }
                )
                if t_res.success and t_res.data is not None:
                    raw_tool = json.dumps(t_res.data, ensure_ascii=False)[:400]
                    tool_context_lines.append(f"- 工具 {t_res.tool_name}: {raw_tool}")

        tool_context = (
            "【业务工具返回】\n" + "\n".join(tool_context_lines) if tool_context_lines else ""
        )

        # 6. 读取近期对话历史并调用双模模型网关（含超时 6s 保响应率熔断）
        history = await self._load_recent_history(db, conv.id, exclude_msg_id=user_msg.id)
        messages = build_messages(
            custom_system_prompt=str(cfg.get("system_prompt", "")),
            retrieved_context=retrieved.format_for_prompt(),
            tool_context=tool_context,
            history=history,
            user_text=inp.text,
        )

        timeout_sec = float(cfg.get("model_timeout_seconds", 6.0))
        credits_used = 0
        guardrail_hit = ""
        handoff_required = False
        handoff_reason = ""
        handoff_summary = ""
        degraded_code = ""

        try:
            completion = await self._model_gateway.complete(
                db, agent=agent, messages=messages, timeout_seconds=timeout_sec
            )
            raw_reply = completion.content
            credits_used = await self._billing.settle_usage(
                db,
                agent=agent,
                request_id=trace_id,
                model_name=completion.model_name,
                prompt_tokens=completion.prompt_tokens,
                completion_tokens=completion.completion_tokens,
                credits_cost=completion.credits_cost,
            )
        except ModelGatewayError as exc:
            if exc.code == "MODEL_TIMEOUT":
                raw_reply = "您好，当前咨询量较大，我已记录您的问题并为您优先转接人工客服跟进。"
                handoff_required = True
                handoff_reason = "模型响应超时自动兜底"
                handoff_summary = f"模型超时兜底；最近消息：「{inp.text[:80]}」"
                degraded_code = exc.code
            else:
                await db.rollback()
                raise

        # 7. 输出电商合规硬护栏（防导流私域、防乱承诺赔付、自定义违禁词）
        extra_words = list(cfg.get("forbidden_words") or [])
        verdict = self._guardrail.inspect_output(raw_reply, extra_forbidden_words=extra_words)
        final_reply = verdict.safe_reply
        if not verdict.allowed:
            guardrail_hit = verdict.rule_code
            record_guardrail_hit(verdict.rule_code)
            db.add(
                GuardrailEvent(
                    workspace_id=agent.workspace_id,
                    conversation_id=conv.id,
                    rule_code=verdict.rule_code,
                    action_taken="handoff" if verdict.require_handoff else "rewrite",
                    detail=raw_reply[:200],
                )
            )
            if verdict.require_handoff:
                handoff_required = True
                handoff_reason = f"输出命中合规护栏: {verdict.rule_code}"
                handoff_summary = f"模型草稿命中 {verdict.rule_code}，已拦截并转人工"
                conv.mode = "human"

        delivery_action = (
            "handoff"
            if handoff_required
            else ("suggestion" if inp.reply_mode == "copilot" else "send")
        )

        bot_msg = Message(
            workspace_id=agent.workspace_id,
            conversation_id=conv.id,
            role="assistant",
            content_text=final_reply,
            tool_calls_json=tool_calls_log,
            guardrail_hit=guardrail_hit,
            trace_id=trace_id,
        )
        db.add(bot_msg)
        await db.commit()
        await db.refresh(bot_msg)

        return ChatResult(
            conversation_id=conv.id,
            message_id=bot_msg.id,
            trace_id=trace_id,
            reply_text=final_reply,
            delivery_action=delivery_action,
            billing_mode=agent.billing_mode,
            credits_used=credits_used,
            emotion_state=conv.emotion_state,
            handoff_required=handoff_required,
            handoff_reason=handoff_reason,
            handoff_summary=handoff_summary,
            guardrail_hit=guardrail_hit,
            degraded_code=degraded_code,
            tool_calls=tool_calls_log,
        )

    async def stream(
        self, db: AsyncSession, agent: Agent, inp: ChatInput
    ) -> AsyncIterator[StreamEvent]:
        """输出标准化 SSE 过程事件流，便于挂件与开发者客户端展示实时状态。"""
        yield StreamEvent(
            event="status", data={"stage": "analyzing", "detail": "正在分析您的问题..."}
        )
        result = await self.run(db, agent, inp)
        for tc in result.tool_calls:
            yield StreamEvent(event="tool_call", data=tc)

        if result.handoff_required:
            yield StreamEvent(
                event="handoff",
                data={
                    "reason": result.handoff_reason,
                    "summary": result.handoff_summary,
                    "guardrail_hit": result.guardrail_hit,
                },
            )

        # 按块流式推送回复文本（后续接真流式模型时可无缝改为上游逐 token 吐出）
        chunk_size = 16
        text = result.reply_text
        event_name = "suggestion" if result.delivery_action == "suggestion" else "delta"
        for i in range(0, len(text), chunk_size):
            yield StreamEvent(event=event_name, data={"text": text[i : i + chunk_size]})

        yield StreamEvent(
            event="done",
            data={
                "conversation_id": str(result.conversation_id),
                "message_id": str(result.message_id),
                "trace_id": result.trace_id,
                "delivery_action": result.delivery_action,
                "billing_mode": result.billing_mode,
                "credits_used": result.credits_used,
                "emotion_state": result.emotion_state,
                "guardrail_hit": result.guardrail_hit,
                "degraded_code": result.degraded_code,
            },
        )

    async def _get_or_create_conversation(
        self, db: AsyncSession, agent: Agent, inp: ChatInput
    ) -> Conversation:
        stmt = select(Conversation).where(
            Conversation.workspace_id == agent.workspace_id,
            Conversation.channel_type == inp.channel_type,
            Conversation.external_conv_id == inp.external_conv_id,
        )
        conv = (await db.execute(stmt)).scalar_one_or_none()
        if conv is not None:
            return conv
        try:
            async with db.begin_nested():
                conv = Conversation(
                    workspace_id=agent.workspace_id,
                    agent_id=agent.id,
                    channel_type=inp.channel_type,
                    external_conv_id=inp.external_conv_id,
                    end_user_id=inp.end_user_id,
                    mode="ai",
                )
                db.add(conv)
                await db.flush()
            return conv
        except IntegrityError:
            conv = (await db.execute(stmt)).scalar_one_or_none()
            if conv is None:
                raise
            return conv

    async def _load_recent_history(
        self, db: AsyncSession, conversation_id: int, *, exclude_msg_id: int
    ) -> list[dict[str, str]]:
        stmt = (
            select(Message)
            .where(Message.conversation_id == conversation_id, Message.id != exclude_msg_id)
            .order_by(Message.created_at.desc())
            .limit(6)
        )
        rows = list((await db.execute(stmt)).scalars().all())
        rows.reverse()
        return [
            {"role": "assistant" if m.role != "user" else "user", "content": m.content_text}
            for m in rows
            if m.content_text
        ]
