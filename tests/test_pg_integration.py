"""DB 连接池参数化、Alembic 漂移白名单、知识检索确定性与真实 PostgreSQL 16 集成测试。"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from alembic.autogenerate.api import AutogenContext
from alembic.autogenerate.compare import constraints as alembic_constraints
from alembic.config import Config as AlembicConfig
from alembic.operations import ops as alembic_ops
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Column, Index, MetaData, String, Table, select, text
from sqlalchemy.dialects import postgresql as pg_dialect
from sqlalchemy.exc import IntegrityError

from core.billing.service import BillingService
from core.db.base import Base, DatabaseManager
from core.db.models import (
    Agent,
    CommerceProduct,
    CreditAccount,
    CreditLedger,
    KnowledgeChunk,
    ToolDefinition,
    Workspace,
    utc_now,
)
from core.errors import AppError, ErrorCode
from core.ids import generate_id
from core.knowledge.retriever import KnowledgeRetriever

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SKIP_PG_REASON = "未设置 TEST_POSTGRES_URL，跳过真实 PostgreSQL 集成测试"


def _load_alembic_env_module() -> ModuleType:
    """从仓库 alembic/env.py 动态加载模块，避免与第三方 alembic 包名冲突。"""
    env_path = _REPO_ROOT / "alembic" / "env.py"
    spec = importlib.util.spec_from_file_location("agent_platform_alembic_env", env_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _get_test_postgres_url() -> str:
    """读取 TEST_POSTGRES_URL；未配置时跳过真实 PostgreSQL 集成测试。"""
    raw = os.environ.get("TEST_POSTGRES_URL", "").strip()
    if not raw:
        pytest.skip(_SKIP_PG_REASON)
    if raw.startswith("postgresql://"):
        return "postgresql+asyncpg://" + raw.removeprefix("postgresql://")
    return raw


def _run_alembic(pg_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    """以子进程执行 Alembic CLI（通过 DATABASE_URL 注入目标 PostgreSQL 连接串）。"""
    env = os.environ.copy()
    env["DATABASE_URL"] = pg_url
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------------------------------------------------------------------
# 一、零依赖单元测试（始终执行，无需外部 PostgreSQL）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_database_manager_pool_params_sqlite_vs_postgres() -> None:
    """验证 SQLite 跳过池参数、PostgreSQL 透传自定义池参数且 alembic.ini 无明文凭据。"""
    # 1. SQLite：即使传入自定义池参数也能正常创建引擎并执行查询
    sqlite_mgr = DatabaseManager(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        pool_size=15,
        max_overflow=25,
        pool_recycle=900,
        pool_timeout=12,
    )
    try:
        async with sqlite_mgr.session_factory() as db:
            val = (await db.execute(text("SELECT 1"))).scalar_one()
            assert val == 1
    finally:
        await sqlite_mgr.dispose()

    # 2. PostgreSQL：懒创建引擎（不建立真实连接），校验底层连接池参数全部按配置生效
    pg_mgr = DatabaseManager(
        "postgresql+asyncpg://demo:demo@127.0.0.1:5432/demo_db",
        echo=False,
        pool_size=15,
        max_overflow=25,
        pool_recycle=900,
        pool_timeout=12,
    )
    try:
        engine_pool: Any = pg_mgr.engine.sync_engine.pool
        assert engine_pool.size() == 15
        assert engine_pool._max_overflow == 25
        assert engine_pool._recycle == 900
        assert engine_pool._timeout == 12
        assert engine_pool._pre_ping is True
    finally:
        await pg_mgr.dispose()

    # 3. 确认 alembic.ini 已移除硬编码明文开发库凭据，且日志段配置完整可被 Alembic CLI 正常加载
    alembic_cfg = AlembicConfig(str(_REPO_ROOT / "alembic.ini"))
    assert (alembic_cfg.get_main_option("sqlalchemy.url") or "").strip() == ""
    assert alembic_cfg.get_section_option("logger_sqlalchemy", "qualname") == "sqlalchemy.engine"
    assert alembic_cfg.get_section_option("logger_alembic", "qualname") == "alembic"


def test_alembic_env_include_object_and_schema_alignment() -> None:
    """验证 alembic/env.py 的白名单过滤精度，以及补齐后的 ORM 索引与约束零漂移对齐。"""
    env_mod = _load_alembic_env_module()
    include_object = env_mod.include_object

    meta = MetaData()
    kb_table = Table(
        "knowledge_chunks",
        meta,
        Column("content_tsv", String),
        Column("embedding", String),
        Column("content", String),
        Column("kb_id", String),
    )
    other_table = Table(
        "other_table",
        meta,
        Column("content_tsv", String),
        Column("embedding", String),
    )
    gin_idx = Index("idx_kb_chunks_tsv", kb_table.c.content_tsv)
    normal_idx = Index("idx_kb_chunks_ws_kb", kb_table.c.kb_id)

    # 精确豁免 PG 专有列与 GIN 索引
    assert include_object(kb_table.c.content_tsv, "content_tsv", "column", True, None) is False
    assert include_object(kb_table.c.embedding, "embedding", "column", True, None) is False
    assert include_object(gin_idx, "idx_kb_chunks_tsv", "index", True, None) is False

    # 不误忽略普通列、其他表的同名列、普通索引与表本身
    assert include_object(kb_table.c.content, "content", "column", True, None) is True
    assert include_object(other_table.c.content_tsv, "content_tsv", "column", True, None) is True
    assert include_object(other_table.c.embedding, "embedding", "column", True, None) is True
    assert include_object(normal_idx, "idx_kb_chunks_ws_kb", "index", True, None) is True
    assert include_object(kb_table, "knowledge_chunks", "table", True, None) is True

    # 验证补齐的 3 条业务索引已在 ORM Base.metadata 中声明
    sub_indexes = {ix.name for ix in Base.metadata.tables["workspace_subscriptions"].indexes}
    assert "idx_workspace_subs_ws" in sub_indexes

    kb_indexes = {
        str(ix.name): ix for ix in Base.metadata.tables["knowledge_chunks"].indexes if ix.name
    }
    assert "idx_kb_chunks_ws_kb" in kb_indexes
    assert kb_indexes["idx_kb_chunks_ws_kb"].dialect_options["postgresql"]["where"] is not None
    assert kb_indexes["idx_kb_chunks_ws_kb"].dialect_options["sqlite"]["where"] is not None

    msg_indexes = {ix.name for ix in Base.metadata.tables["messages"].indexes}
    assert "idx_messages_conv" in msg_indexes

    # 模拟 PostgreSQL 反射结果：校验未命名 UNIQUE 约束与 GIN 索引过滤后均产生 0 漂移
    dialect = pg_dialect.dialect()
    cases: list[tuple[str, list[dict[str, Any]], list[dict[str, Any]]]] = [
        (
            "fulfillment_records",
            [
                {
                    "name": "fulfillment_records_blade_tenant_id_fulfillment_id_key",
                    "column_names": ["blade_tenant_id", "fulfillment_id"],
                }
            ],
            [],
        ),
        (
            "credit_ledger",
            [
                {
                    "name": "credit_ledger_workspace_id_request_id_change_type_key",
                    "column_names": ["workspace_id", "request_id", "change_type"],
                }
            ],
            [],
        ),
        (
            "conversations",
            [
                {
                    "name": "conversations_workspace_id_channel_type_external_conv_id_key",
                    "column_names": ["workspace_id", "channel_type", "external_conv_id"],
                }
            ],
            [],
        ),
        (
            "knowledge_chunks",
            [],
            [
                {
                    "name": "idx_kb_chunks_ws_kb",
                    "column_names": ["workspace_id", "kb_id"],
                    "unique": False,
                    "dialect_options": {"postgresql_where": "(is_deleted = 0)"},
                },
                {
                    "name": "idx_kb_chunks_tsv",
                    "column_names": ["content_tsv"],
                    "unique": False,
                    "dialect_options": {"postgresql_using": "gin"},
                },
            ],
        ),
    ]
    for table_name, reflected_uqs, reflected_idxs in cases:
        meta_table = Base.metadata.tables[table_name]
        conn_meta = MetaData()
        conn_cols = [Column(c.name, c.type, nullable=c.nullable) for c in meta_table.columns]
        if table_name == "knowledge_chunks":
            conn_cols.append(Column("content_tsv", pg_dialect.TSVECTOR()))
        conn_table = Table(table_name, conn_meta, *conn_cols)

        insp = MagicMock()
        insp.bind.dialect = dialect
        insp.get_unique_constraints.return_value = reflected_uqs
        insp.get_indexes.return_value = reflected_idxs

        mc = MigrationContext.configure(
            dialect=dialect,
            opts={"include_object": include_object},
        )
        ac = AutogenContext(mc, metadata=Base.metadata)
        ac.inspector = insp
        mod_ops = alembic_ops.ModifyTableOps(table_name, [])
        alembic_constraints._compare_indexes_and_uniques(
            ac, mod_ops, None, table_name, conn_table, meta_table
        )
        assert mod_ops.ops == [], f"表 {table_name} 检测到非预期漂移: {mod_ops.ops}"


@pytest.mark.asyncio
async def test_knowledge_retriever_deterministic_order_and_isolation() -> None:
    """验证 KnowledgeRetriever 按 (created_at DESC, id DESC) 确定性排序并执行租户与软删隔离。"""
    mgr = DatabaseManager("sqlite+aiosqlite:///:memory:", echo=False)
    retriever = KnowledgeRetriever()
    try:
        async with mgr.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        t_old = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
        t_new = datetime(2026, 1, 2, 10, 0, 0, tzinfo=UTC)

        async with mgr.session_factory() as db:
            ws1 = Workspace(name="空间A", blade_tenant_id="000000", owner_blade_user_id=95001)
            ws2 = Workspace(name="空间B", blade_tenant_id="000000", owner_blade_user_id=95002)
            db.add_all([ws1, ws2])
            await db.flush()

            # 3 条同分片段：按 created_at DESC, id DESC 排序应为 c_new_high -> c_new_low -> c_old
            c_old = KnowledgeChunk(
                id=1001,
                workspace_id=ws1.id,
                kb_id=1,
                doc_id=1,
                content="七天无理由退货说明（较早版本）",
                created_at=t_old,
                status=1,
                is_deleted=0,
            )
            c_new_low = KnowledgeChunk(
                id=1002,
                workspace_id=ws1.id,
                kb_id=1,
                doc_id=1,
                content="七天无理由退货说明（同时间较小ID）",
                created_at=t_new,
                status=1,
                is_deleted=0,
            )
            c_new_high = KnowledgeChunk(
                id=1003,
                workspace_id=ws1.id,
                kb_id=1,
                doc_id=1,
                content="七天无理由退货说明（同时间较大ID）",
                created_at=t_new,
                status=1,
                is_deleted=0,
            )
            # 软删除 / 停用 / 跨工作空间记录必须被严格隔离
            c_deleted = KnowledgeChunk(
                id=1004,
                workspace_id=ws1.id,
                kb_id=1,
                doc_id=1,
                content="七天无理由退货说明（已软删除）",
                created_at=t_new + timedelta(days=1),
                status=1,
                is_deleted=1,
            )
            c_disabled = KnowledgeChunk(
                id=1005,
                workspace_id=ws1.id,
                kb_id=1,
                doc_id=1,
                content="七天无理由退货说明（已停用）",
                created_at=t_new + timedelta(days=1),
                status=0,
                is_deleted=0,
            )
            c_other_ws = KnowledgeChunk(
                id=1006,
                workspace_id=ws2.id,
                kb_id=1,
                doc_id=1,
                content="七天无理由退货说明（其他空间机密）",
                created_at=t_new + timedelta(days=1),
                status=1,
                is_deleted=0,
            )
            db.add_all([c_old, c_new_low, c_new_high, c_deleted, c_disabled, c_other_ws])

            # 商品确定性排序与隔离测试
            p_old = CommerceProduct(
                id=2001,
                workspace_id=ws1.id,
                external_product_id="sku_old",
                title="纯棉T恤经典款",
                created_at=t_old,
                status=1,
                is_deleted=0,
            )
            p_new_low = CommerceProduct(
                id=2002,
                workspace_id=ws1.id,
                external_product_id="sku_new_low",
                title="纯棉T恤新款A",
                created_at=t_new,
                status=1,
                is_deleted=0,
            )
            p_new_high = CommerceProduct(
                id=2003,
                workspace_id=ws1.id,
                external_product_id="sku_new_high",
                title="纯棉T恤新款B",
                created_at=t_new,
                status=1,
                is_deleted=0,
            )
            p_deleted = CommerceProduct(
                id=2004,
                workspace_id=ws1.id,
                external_product_id="sku_deleted",
                title="纯棉T恤已删",
                created_at=t_new + timedelta(days=1),
                status=1,
                is_deleted=1,
            )
            p_other_ws = CommerceProduct(
                id=2005,
                workspace_id=ws2.id,
                external_product_id="sku_other",
                title="纯棉T恤他店",
                created_at=t_new + timedelta(days=1),
                status=1,
                is_deleted=0,
            )
            db.add_all([p_old, p_new_low, p_new_high, p_deleted, p_other_ws])
            await db.commit()
            ws1_id = ws1.id

        async with mgr.session_factory() as db:
            ctx = await retriever.retrieve(db, workspace_id=ws1_id, query="七天无理由退货", top_k=3)
            assert [c.id for c in ctx.chunks] == [1003, 1002, 1001]

            p_ctx = await retriever.retrieve(db, workspace_id=ws1_id, query="纯棉T恤", top_k=2)
            assert [p.id for p in p_ctx.products] == [2003, 2002]

            by_ids_ctx = await retriever.retrieve(
                db,
                workspace_id=ws1_id,
                query="",
                product_ids=["sku_old", "sku_new_low", "sku_new_high", "sku_deleted", "sku_other"],
            )
            assert [p.id for p in by_ids_ctx.products] == [2003, 2002, 2001]
            assert by_ids_ctx.chunks == []
    finally:
        await mgr.dispose()


@pytest.mark.asyncio
async def test_knowledge_retriever_postgres_fts_path_and_fallback() -> None:
    """验证 PostgreSQL 方言下优先走参数化 content_tsv/ts_rank 查询，无命中时平滑回退双字词匹配。"""
    retriever = KnowledgeRetriever()

    # 场景 1：PG 全文检索命中 -> 保留 ts_rank 返回顺序并核验 SQL 三重隔离条件
    chunk_hi = KnowledgeChunk(id=3001, workspace_id=77, kb_id=1, doc_id=1, content="refund policy")
    chunk_lo = KnowledgeChunk(id=3002, workspace_id=77, kb_id=1, doc_id=1, content="refund note")

    executed_calls: list[tuple[str, Any]] = []

    async def _fake_execute_hit(stmt: Any, params: Any = None) -> Any:
        sql = str(stmt)
        executed_calls.append((sql, params))
        res = MagicMock()
        if "content_tsv @@ plainto_tsquery('simple', :q)" in sql:
            res.scalars.return_value.all.return_value = [3001, 3002]
        elif "FROM commerce_products" in sql:
            res.scalars.return_value.all.return_value = []
        else:
            # 故意乱序返回，验证按 PG ts_rank 的 chunk_ids 重排
            res.scalars.return_value.all.return_value = [chunk_lo, chunk_hi]
        return res

    fake_pg_db = MagicMock()
    fake_pg_db.bind = MagicMock()
    fake_pg_db.bind.dialect = pg_dialect.dialect()
    fake_pg_db.execute = AsyncMock(side_effect=_fake_execute_hit)

    res_hit = await retriever.retrieve(fake_pg_db, workspace_id=77, query="refund policy", top_k=2)
    assert [c.id for c in res_hit.chunks] == [3001, 3002]

    fts_calls = [(sql, p) for sql, p in executed_calls if "content_tsv" in sql]
    assert len(fts_calls) == 1
    fts_sql, fts_params = fts_calls[0]
    assert "workspace_id = :workspace_id" in fts_sql
    assert "is_deleted = 0" in fts_sql
    assert "status = 1" in fts_sql
    assert "ts_rank(content_tsv, plainto_tsquery('simple', :q))" in fts_sql
    assert fts_params == {"workspace_id": 77, "q": "refund policy", "top_k": 2}

    # 场景 2：PG 全文检索无命中 -> 平滑回退到确定性双字词检索
    fallback_chunk = KnowledgeChunk(
        id=3009, workspace_id=77, kb_id=1, doc_id=1, content="支持七天无理由退货"
    )
    fallback_calls: list[str] = []

    async def _fake_execute_miss(stmt: Any, params: Any = None) -> Any:
        sql = str(stmt)
        fallback_calls.append(sql)
        res = MagicMock()
        if "content_tsv @@ plainto_tsquery('simple', :q)" in sql:
            res.scalars.return_value.all.return_value = []
        elif "FROM commerce_products" in sql:
            res.scalars.return_value.all.return_value = []
        else:
            res.scalars.return_value.all.return_value = [fallback_chunk]
        return res

    fake_pg_db_miss = MagicMock()
    fake_pg_db_miss.bind = MagicMock()
    fake_pg_db_miss.bind.dialect = pg_dialect.dialect()
    fake_pg_db_miss.execute = AsyncMock(side_effect=_fake_execute_miss)

    res_fallback = await retriever.retrieve(
        fake_pg_db_miss, workspace_id=77, query="七天无理由退货", top_k=2
    )
    assert [c.id for c in res_fallback.chunks] == [3009]
    assert any("content_tsv" in sql for sql in fallback_calls)
    assert any("FROM knowledge_chunks" in sql and "ORDER BY" in sql for sql in fallback_calls)


# ---------------------------------------------------------------------------
# 二、真实 PostgreSQL 16 (pgvector) 集成测试（需配置 TEST_POSTGRES_URL）
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def pg_db_manager() -> AsyncIterator[DatabaseManager]:
    """为真实 PostgreSQL 用例准备最新迁移结构与独立连接池管理器。"""
    pg_url = _get_test_postgres_url()
    up = _run_alembic(pg_url, "upgrade", "head")
    assert up.returncode == 0, f"alembic upgrade head 失败:\n{up.stdout}\n{up.stderr}"

    mgr = DatabaseManager(
        pg_url,
        echo=False,
        pool_size=8,
        max_overflow=8,
        pool_recycle=300,
        pool_timeout=15,
    )
    try:
        yield mgr
    finally:
        await mgr.dispose()


@pytest.mark.pg_integration
def test_pg_alembic_upgrade_check_downgrade_cycle() -> None:
    """验证真实 PostgreSQL 空库升级、alembic check 零漂移、完整回滚与重升闭环。"""
    pg_url = _get_test_postgres_url()

    # 先收敛至 head 再回滚至 base，确保从纯净空库开始验收
    r_init = _run_alembic(pg_url, "upgrade", "head")
    assert r_init.returncode == 0, f"初始 upgrade head 失败:\n{r_init.stdout}\n{r_init.stderr}"

    r_down1 = _run_alembic(pg_url, "downgrade", "base")
    assert r_down1.returncode == 0, f"清空 downgrade base 失败:\n{r_down1.stdout}\n{r_down1.stderr}"

    r_up1 = _run_alembic(pg_url, "upgrade", "head")
    assert r_up1.returncode == 0, f"空库 upgrade head 失败:\n{r_up1.stdout}\n{r_up1.stderr}"

    r_check1 = _run_alembic(pg_url, "check")
    assert r_check1.returncode == 0, (
        f"空库 upgrade head 后 alembic check 检测到 Schema 漂移:\n"
        f"{r_check1.stdout}\n{r_check1.stderr}"
    )

    r_down2 = _run_alembic(pg_url, "downgrade", "base")
    assert r_down2.returncode == 0, f"二次 downgrade base 失败:\n{r_down2.stdout}\n{r_down2.stderr}"

    r_up2 = _run_alembic(pg_url, "upgrade", "head")
    assert r_up2.returncode == 0, f"重升 upgrade head 失败:\n{r_up2.stdout}\n{r_up2.stderr}"

    r_check2 = _run_alembic(pg_url, "check")
    assert r_check2.returncode == 0, (
        f"重升后 alembic check 检测到 Schema 漂移:\n{r_check2.stdout}\n{r_check2.stderr}"
    )


@pytest.mark.pg_integration
@pytest.mark.asyncio
async def test_pg_partial_unique_indexes_and_pg_types(pg_db_manager: DatabaseManager) -> None:
    """验证真实 PostgreSQL 下 JSONB/TIMESTAMPTZ 与部分唯一索引（未删冲突、软删后允许同名重建）。"""
    owner_uid = generate_id()
    tenant_id = "pgt001"

    # 1. workspaces 部分唯一索引 + TIMESTAMPTZ
    async with pg_db_manager.session_factory() as db:
        ws1 = Workspace(
            name="PG部分唯一测试空间",
            blade_tenant_id=tenant_id,
            owner_blade_user_id=owner_uid,
            is_deleted=0,
        )
        db.add(ws1)
        await db.commit()
        await db.refresh(ws1)
        assert ws1.created_at.tzinfo is not None
        ws1_id = ws1.id

    async with pg_db_manager.session_factory() as db:
        db.add(
            Workspace(
                name="重复活跃空间",
                blade_tenant_id=tenant_id,
                owner_blade_user_id=owner_uid,
                is_deleted=0,
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

    async with pg_db_manager.session_factory() as db:
        old_ws = await db.get(Workspace, ws1_id)
        assert old_ws is not None
        old_ws.is_deleted = 1
        await db.commit()

    async with pg_db_manager.session_factory() as db:
        ws2 = Workspace(
            name="软删重建后空间",
            blade_tenant_id=tenant_id,
            owner_blade_user_id=owner_uid,
            is_deleted=0,
        )
        db.add(ws2)
        await db.flush()
        agent = Agent(
            workspace_id=ws2.id,
            name="PG测试Agent",
            billing_mode="hosted",
            model_name="deepseek-chat",
            config_json={"welcome": "你好", "nested": {"retry": 2}},
        )
        db.add(agent)
        await db.commit()
        await db.refresh(agent)
        assert agent.config_json == {"welcome": "你好", "nested": {"retry": 2}}
        ws2_id = ws2.id
        agent_id = agent.id

    # 2. tool_definitions 部分唯一索引
    async with pg_db_manager.session_factory() as db:
        t1 = ToolDefinition(
            workspace_id=ws2_id,
            agent_id=agent_id,
            name="query_order",
            endpoint_url="https://api.example.com/v1/order",
            input_schema_json={"type": "object", "required": ["order_id"]},
            is_deleted=0,
        )
        db.add(t1)
        await db.commit()
        t1_id = t1.id

    async with pg_db_manager.session_factory() as db:
        db.add(
            ToolDefinition(
                workspace_id=ws2_id,
                agent_id=agent_id,
                name="query_order",
                endpoint_url="https://api.example.com/v2/order",
                is_deleted=0,
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

    async with pg_db_manager.session_factory() as db:
        old_tool = await db.get(ToolDefinition, t1_id)
        assert old_tool is not None
        old_tool.is_deleted = 1
        await db.commit()

    async with pg_db_manager.session_factory() as db:
        t2 = ToolDefinition(
            workspace_id=ws2_id,
            agent_id=agent_id,
            name="query_order",
            endpoint_url="https://api.example.com/v2/order",
            is_deleted=0,
        )
        db.add(t2)
        await db.commit()
        assert t2.id != t1_id

    # 3. commerce_products 部分唯一索引 + JSONB
    async with pg_db_manager.session_factory() as db:
        p1 = CommerceProduct(
            workspace_id=ws2_id,
            external_product_id="pg_prod_001",
            title="PG测试羽绒服",
            skus_json=[{"sku_id": "s1", "name": "黑色L", "price": "399", "stock": 18}],
            is_deleted=0,
        )
        db.add(p1)
        await db.commit()
        await db.refresh(p1)
        assert p1.skus_json[0]["sku_id"] == "s1"
        assert p1.synced_at.tzinfo is not None
        p1_id = p1.id

    async with pg_db_manager.session_factory() as db:
        db.add(
            CommerceProduct(
                workspace_id=ws2_id,
                external_product_id="pg_prod_001",
                title="PG重复商品",
                is_deleted=0,
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

    async with pg_db_manager.session_factory() as db:
        old_prod = await db.get(CommerceProduct, p1_id)
        assert old_prod is not None
        old_prod.is_deleted = 1
        await db.commit()

    async with pg_db_manager.session_factory() as db:
        p2 = CommerceProduct(
            workspace_id=ws2_id,
            external_product_id="pg_prod_001",
            title="PG软删重建商品",
            is_deleted=0,
        )
        db.add(p2)
        await db.commit()
        assert p2.id != p1_id


@pytest.mark.pg_integration
@pytest.mark.asyncio
async def test_pg_concurrent_cas_settle_usage_consistency(
    pg_db_manager: DatabaseManager,
) -> None:
    """验证真实 PostgreSQL 下多并发连接执行 settle_usage CAS 扣点账务严格守恒且幂等。"""
    billing = BillingService()
    owner_uid = generate_id()

    async with pg_db_manager.session_factory() as db:
        ws = Workspace(
            name="PG并发扣点空间",
            blade_tenant_id="pgt002",
            owner_blade_user_id=owner_uid,
        )
        db.add(ws)
        await db.flush()
        agent = Agent(
            workspace_id=ws.id,
            name="PG托管Agent",
            billing_mode="hosted",
            model_name="deepseek-chat",
        )
        db.add(agent)
        db.add(
            CreditAccount(
                workspace_id=ws.id,
                monthly_balance=50,
                monthly_expires_at=utc_now() + timedelta(days=30),
                pack_balance=500,
                lock_version=0,
            )
        )
        await db.commit()
        ws_id = ws.id
        agent_id = agent.id

    worker_count = 12
    cost_each = 10

    async def _worker(idx: int) -> int:
        # 真实高并发下若单次事务内 CAS 连续冲突 5 次抛出 409 CONFLICT，由独立新事务重试直至账务落盘
        for _ in range(10):
            async with pg_db_manager.session_factory() as sess:
                ag = await sess.get(Agent, agent_id)
                assert ag is not None
                try:
                    used = await billing.settle_usage(
                        sess,
                        agent=ag,
                        request_id=f"pg_cas_req_{ws_id}_{idx}",
                        model_name="deepseek-chat",
                        prompt_tokens=100,
                        completion_tokens=40,
                        credits_cost=cost_each,
                    )
                    await sess.commit()
                    return used
                except AppError as exc:
                    await sess.rollback()
                    if exc.code == ErrorCode.CONFLICT:
                        await asyncio.sleep(0.01)
                        continue
                    raise
        raise AssertionError("PG 并发 CAS 重试次数耗尽仍未成功")

    results = await asyncio.gather(*(_worker(i) for i in range(worker_count)))
    assert sum(results) == worker_count * cost_each

    async with pg_db_manager.session_factory() as db:
        acct = await db.get(CreditAccount, ws_id)
        assert acct is not None
        assert acct.monthly_balance == 0
        assert acct.pack_balance == 550 - worker_count * cost_each
        assert acct.lock_version == worker_count

        ledgers = list(
            (
                await db.execute(
                    select(CreditLedger).where(
                        CreditLedger.workspace_id == ws_id,
                        CreditLedger.change_type == "CONSUME",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(ledgers) == worker_count

    # 重复结算同一 request_id：幂等返回原扣减额且不递增 lock_version
    async with pg_db_manager.session_factory() as db:
        ag = await db.get(Agent, agent_id)
        assert ag is not None
        replayed = await billing.settle_usage(
            db,
            agent=ag,
            request_id=f"pg_cas_req_{ws_id}_0",
            model_name="deepseek-chat",
            prompt_tokens=100,
            completion_tokens=40,
            credits_cost=cost_each,
        )
        await db.commit()
        assert replayed == cost_each

    async with pg_db_manager.session_factory() as db:
        acct = await db.get(CreditAccount, ws_id)
        assert acct is not None
        assert acct.pack_balance == 550 - worker_count * cost_each
        assert acct.lock_version == worker_count


@pytest.mark.pg_integration
@pytest.mark.asyncio
async def test_pg_knowledge_retriever_content_tsv_and_tenant_isolation(
    pg_db_manager: DatabaseManager,
) -> None:
    """验证真实 PostgreSQL 下 KnowledgeRetriever 命中 content_tsv 全文检索并严格执行租户隔离。"""
    retriever = KnowledgeRetriever()
    uid_a = generate_id()
    uid_b = generate_id()

    async with pg_db_manager.session_factory() as db:
        ws_a = Workspace(name="PG检索空间A", blade_tenant_id="pgt003", owner_blade_user_id=uid_a)
        ws_b = Workspace(name="PG检索空间B", blade_tenant_id="pgt003", owner_blade_user_id=uid_b)
        db.add_all([ws_a, ws_b])
        await db.flush()

        c_rank_high = KnowledgeChunk(
            workspace_id=ws_a.id,
            kb_id=1,
            doc_id=1,
            content="refund policy refund policy shipping fee refund policy",
            status=1,
            is_deleted=0,
        )
        c_rank_low = KnowledgeChunk(
            workspace_id=ws_a.id,
            kb_id=1,
            doc_id=1,
            content="general refund policy note for buyers",
            status=1,
            is_deleted=0,
        )
        c_cn_fallback = KnowledgeChunk(
            workspace_id=ws_a.id,
            kb_id=1,
            doc_id=2,
            content="本店支持七天无理由退货，寄回运费由买家承担",
            status=1,
            is_deleted=0,
        )
        c_deleted = KnowledgeChunk(
            workspace_id=ws_a.id,
            kb_id=1,
            doc_id=1,
            content="refund policy refund policy deleted secret",
            status=1,
            is_deleted=1,
        )
        c_disabled = KnowledgeChunk(
            workspace_id=ws_a.id,
            kb_id=1,
            doc_id=1,
            content="refund policy refund policy disabled secret",
            status=0,
            is_deleted=0,
        )
        c_other_ws = KnowledgeChunk(
            workspace_id=ws_b.id,
            kb_id=1,
            doc_id=1,
            content="refund policy refund policy tenant b secret",
            status=1,
            is_deleted=0,
        )
        db.add_all([c_rank_high, c_rank_low, c_cn_fallback, c_deleted, c_disabled, c_other_ws])
        await db.commit()

        ws_a_id = ws_a.id
        high_id = c_rank_high.id
        low_id = c_rank_low.id
        cn_id = c_cn_fallback.id

    async with pg_db_manager.session_factory() as db:
        # 1. 确认 PostgreSQL STORED GENERATED content_tsv 列已自动生成
        tsv_populated = (
            await db.execute(
                text("SELECT content_tsv IS NOT NULL FROM knowledge_chunks WHERE id = :cid"),
                {"cid": high_id},
            )
        ).scalar_one()
        assert tsv_populated is True

        # 2. 命中 content_tsv 全文索引：按 ts_rank 排序，且严格隔离软删、停用与他租户数据
        ctx_fts = await retriever.retrieve(db, workspace_id=ws_a_id, query="refund policy", top_k=4)
        assert [c.id for c in ctx_fts.chunks] == [high_id, low_id]

        # 3. 无空格连续中文句（simple 分词无直接词元命中）平滑回退到双字词匹配且保持隔离
        ctx_cn = await retriever.retrieve(
            db, workspace_id=ws_a_id, query="七天无理由退货运费", top_k=2
        )
        assert [c.id for c in ctx_cn.chunks] == [cn_id]
