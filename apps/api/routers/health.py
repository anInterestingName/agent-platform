"""存活与就绪健康检查探针（对齐 K8s / go-blade 探针规范）。"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from apps.api.deps import ContainerDep, DbSession
from apps.api.schemas.health import LivenessOut, ReadinessOut

router = APIRouter(tags=["health"])


@router.get("/healthz/live", response_model=LivenessOut)
async def liveness() -> LivenessOut:
    """进程存活探针。"""
    return LivenessOut(status="ok")


@router.get(
    "/healthz/ready",
    response_model=ReadinessOut,
    responses={503: {"model": ReadinessOut}},
)
async def readiness(
    db: DbSession,
    container: ContainerDep,
) -> ReadinessOut | JSONResponse:
    """就绪探针：并行校验 PostgreSQL 与 Redis 依赖健康状态。"""

    async def _check_postgres() -> bool:
        try:
            await db.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def _check_redis() -> bool:
        try:
            return await container.queue.health_check()
        except Exception:
            return False

    pg_ok, redis_ok = await asyncio.gather(_check_postgres(), _check_redis())
    checks = {
        "postgres": "ok" if pg_ok else "error",
        "redis": "ok" if redis_ok else "error",
    }
    if not (pg_ok and redis_ok):
        body = ReadinessOut(status="not_ready", templates=[], checks=checks)
        return JSONResponse(status_code=503, content=body.model_dump())

    return ReadinessOut(
        status="ready",
        templates=container.registry.list_templates(),
        checks=checks,
    )
