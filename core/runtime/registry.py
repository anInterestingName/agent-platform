"""可插拔多 Agent 模板注册中心（所有新垂直 Agent 均按此接口挂载）。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import Agent
from core.runtime.types import ChatInput, ChatResult, StreamEvent


class BaseAgentRunner(ABC):
    """垂直 Agent 模板抽象基类。"""

    template_type: str

    @abstractmethod
    async def run(self, db: AsyncSession, agent: Agent, inp: ChatInput) -> ChatResult:
        """同步执行一轮对话并返回完整结果。"""

    @abstractmethod
    def stream(self, db: AsyncSession, agent: Agent, inp: ChatInput) -> AsyncIterator[StreamEvent]:
        """流式执行一轮对话并持续输出标准 SSE 事件。"""


class AgentRegistry:
    """管理平台已注册的垂直 Agent 模板，实现新业务 Agent 零耦合插拔。"""

    def __init__(self) -> None:
        self._runners: dict[str, BaseAgentRunner] = {}

    def register(self, runner: BaseAgentRunner) -> None:
        self._runners[runner.template_type] = runner

    def get(self, template_type: str) -> BaseAgentRunner:
        runner = self._runners.get(template_type)
        if runner is None:
            raise KeyError(f"未注册的 Agent 模板类型: {template_type}")
        return runner

    def list_templates(self) -> list[str]:
        return sorted(self._runners.keys())
