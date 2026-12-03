"""ARQ Worker 启动配置入口：uv run arq apps.worker.main.WorkerSettings"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from arq.connections import RedisSettings
from arq.cron import cron

from apps.worker.tasks import (
    process_douyin_feige_message,
    refresh_expiring_douyin_tokens,
    shutdown,
    startup,
)
from core.config import Settings, get_settings


def build_worker_redis_settings(settings: Settings | None = None) -> RedisSettings:
    """按需解析 ARQ Worker Redis 连接参数，避免模块导入期触发全局配置加载。"""
    cfg = settings or get_settings()
    return RedisSettings.from_dsn(cfg.redis_url)


def build_worker_settings(settings: Settings | None = None) -> type[Any]:
    """按需构造 ARQ WorkerSettings 类，兼容 CLI 启动与测试注入。"""
    redis_cfg = build_worker_redis_settings(settings)

    class WorkerSettings:
        """ARQ 异步 Worker 配置类。"""

        functions = [process_douyin_feige_message]
        cron_jobs = [cron(refresh_expiring_douyin_tokens, minute={0, 30})]
        on_startup = startup
        on_shutdown = shutdown
        redis_settings = redis_cfg
        max_jobs = 20
        job_timeout = 30

    return WorkerSettings


if TYPE_CHECKING:

    class WorkerSettings:
        """ARQ 异步 Worker 配置类（类型检查静态声明）。"""

        functions: list[Any]
        cron_jobs: list[Any]
        on_startup: Any
        on_shutdown: Any
        redis_settings: RedisSettings
        max_jobs: int
        job_timeout: int


def __getattr__(name: str) -> Any:
    """延迟暴露 WorkerSettings，保持 `uv run arq apps.worker.main.WorkerSettings` 零导入副作用。"""
    if name == "WorkerSettings":
        return build_worker_settings()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
