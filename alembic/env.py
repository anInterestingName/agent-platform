"""Alembic 异步迁移入口。"""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy.sql.schema import SchemaItem

from alembic import context
from core.config import get_settings
from core.db import models as _models  # noqa: F401 - 确保所有 ORM 表注册到 metadata
from core.db.base import Base

# PostgreSQL 专有列与 GIN 索引：刻意不声明在跨方言 ORM 模型中，
# 以保证测试环境 SQLite create_all 零依赖运行
PG_ONLY_COLUMNS: frozenset[tuple[str, str]] = frozenset(
    {
        ("knowledge_chunks", "content_tsv"),
        ("knowledge_chunks", "embedding"),
    }
)
PG_ONLY_INDEXES: frozenset[str] = frozenset({"idx_kb_chunks_tsv"})

config = getattr(context, "config", None)
if config is not None and config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def include_object(
    object_: SchemaItem,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: SchemaItem | None,
) -> bool:
    """白名单豁免 PostgreSQL 专有全文/向量列与 GIN 索引，避免 alembic check 误报漂移。"""
    if type_ == "column" and name is not None:
        table = getattr(object_, "table", None)
        table_name = getattr(table, "name", None)
        if (table_name, name) in PG_ONLY_COLUMNS:
            return False
    if type_ == "index" and name in PG_ONLY_INDEXES:
        return False
    return True


def get_database_url() -> str:
    """解析迁移数据库连接串：优先读 Alembic 运行时配置，否则由 DATABASE_URL 与 Settings 驱动。"""
    if config is not None:
        configured = config.get_main_option("sqlalchemy.url")
        if configured:
            return configured
    env_url = os.environ.get("DATABASE_URL", "").strip()
    if env_url:
        return env_url
    return get_settings().database_url


def run_migrations_offline() -> None:
    """离线模式输出迁移 SQL 脚本。"""
    context.configure(
        url=get_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_object=include_object,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """在线同步连接回调，执行迁移或 alembic check 漂移比对。"""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=include_object,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """建立无连接池异步引擎并执行在线迁移。"""
    if config is None:
        raise RuntimeError("Alembic context.config 未初始化")
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = get_database_url()
    connectable = async_engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    """在线模式运行异步迁移流程。"""
    asyncio.run(run_async_migrations())


if config is not None:
    if context.is_offline_mode():
        run_migrations_offline()
    else:
        run_migrations_online()
