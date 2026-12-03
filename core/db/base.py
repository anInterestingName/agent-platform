"""SQLAlchemy 2.0 异步数据库会话与 Declarative Base。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """全局 ORM 声明基类。"""


class DatabaseManager:
    """封装异步引擎生命周期与 Session 工厂。"""

    def __init__(
        self,
        database_url: str,
        *,
        echo: bool = False,
        pool_size: int = 10,
        max_overflow: int = 20,
        pool_recycle: int = 1800,
        pool_timeout: int = 30,
    ) -> None:
        engine_kwargs: dict[str, Any] = {
            "echo": echo,
            "pool_pre_ping": True,
        }
        # SQLite 默认使用 StaticPool/NullPool，不支持标准连接池大小与回收参数
        if not database_url.lower().startswith("sqlite"):
            engine_kwargs.update(
                {
                    "pool_size": pool_size,
                    "max_overflow": max_overflow,
                    "pool_recycle": pool_recycle,
                    "pool_timeout": pool_timeout,
                }
            )
        self.engine: AsyncEngine = create_async_engine(database_url, **engine_kwargs)
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    async def session(self) -> AsyncIterator[AsyncSession]:
        """生成单次请求作用域内的异步数据库会话。"""
        async with self.session_factory() as sess:
            yield sess

    async def dispose(self) -> None:
        """优雅释放底层连接池资源。"""
        await self.engine.dispose()
