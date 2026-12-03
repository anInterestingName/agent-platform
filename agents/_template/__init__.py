"""新增垂直 Agent 模板的标准示例脚手架（复制此目录并在 AgentRegistry 注册即可上线新产品）。"""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import Agent
from core.runtime.registry import BaseAgentRunner
from core.runtime.types import ChatInput, ChatResult, StreamEvent


class SampleVerticalAgentRunner(BaseAgentRunner):
    """示例垂直 Agent 骨架（如未来扩展：导购 Agent、质检 Agent、内容运营 Agent）。"""

    template_type = "sample_template"

    async def run(self, db: AsyncSession, agent: Agent, inp: ChatInput) -> ChatResult:
        raise NotImplementedError("复制 _template 目录并实现具体垂直 Agent 的编排逻辑")

    async def stream(
        self, db: AsyncSession, agent: Agent, inp: ChatInput
    ) -> AsyncIterator[StreamEvent]:
        raise NotImplementedError("复制 _template 目录并实现流式执行逻辑")
        yield  # pragma: no cover
