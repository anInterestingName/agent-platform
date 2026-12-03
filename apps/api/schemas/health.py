"""存活与就绪健康检查探针（/healthz/*）响应 Schema。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class LivenessOut(BaseModel):
    """存活探针响应。"""

    status: str = "ok"


class ReadinessOut(BaseModel):
    """就绪探针响应（预留 checks 明细字典以便扩展 postgres/redis 探活状态）。"""

    status: str = "ready"
    templates: list[str] = Field(default_factory=list)
    checks: dict[str, str] = Field(default_factory=dict)
