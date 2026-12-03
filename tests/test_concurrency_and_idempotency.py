"""测试并发乐观锁 CAS、履约/工作空间/会话幂等兜底与容器安全雪花 ID。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.sql.dml import Update

from agents.ecommerce_cs.graph import EcommerceCSAgentRunner
from core.billing.service import BillingService, FulfillmentConflictError, FulfillmentSubmitInput
from core.db.base import Base, DatabaseManager
from core.db.models import (
    Agent,
    Conversation,
    CreditAccount,
    CreditLedger,
    EntitlementVersion,
    FulfillmentRecord,
    Workspace,
    utc_now,
)
from core.errors import AppError, ErrorCode
from core.guardrails.ecommerce import EcommerceGuardrail
from core.ids import (
    SnowflakeGenerator,
    _derive_fallback_node_id,
    generate_id,
    init_snowflake,
    init_snowflake_from_redis,
)
from core.runtime.types import ChatInput


async def _create_file_db(tmp_path: Path, name: str) -> DatabaseManager:
    """创建独立文件型 SQLite 数据库以支持多独立 AsyncSession 并发连接。"""
    db_file = tmp_path / name
    mgr = DatabaseManager(f"sqlite+aiosqlite:///{db_file.as_posix()}", echo=False)

    @event.listens_for(mgr.engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn: Any, _: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    async with mgr.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return mgr


@pytest.mark.asyncio
async def test_settle_usage_concurrent_sessions_and_request_idempotency(tmp_path: Path) -> None:
    """多独立 Session 并发扣点无丢更新，且相同 request_id 重复结算保持幂等不双扣。"""
    mgr = await _create_file_db(tmp_path, "billing_concurrent.db")
    billing = BillingService()
    try:
        async with mgr.session_factory() as db:
            ws = Workspace(
                name="并发扣点测试空间",
                blade_tenant_id="000000",
                owner_blade_user_id=81001,
            )
            db.add(ws)
            await db.flush()
            agent = Agent(
                workspace_id=ws.id,
                name="托管测试 Agent",
                billing_mode="hosted",
                model_name="deepseek-chat",
            )
            byok_agent = Agent(
                workspace_id=ws.id,
                name="BYOK 测试 Agent",
                billing_mode="byok",
                model_name="deepseek-chat",
            )
            db.add_all([agent, byok_agent])
            db.add(
                CreditAccount(
                    workspace_id=ws.id,
                    monthly_balance=50,
                    monthly_expires_at=utc_now() + timedelta(days=30),
                    pack_balance=500,
                )
            )
            await db.commit()
            ws_id = ws.id
            hosted_agent_id = agent.id
            byok_agent_id = byok_agent.id

        worker_count = 12
        cost_each = 10

        async def _deduct_once(idx: int) -> int:
            # SQLite 文件库并发写锁可能抛出短时 busy，重试由独立事务完成以验证最终账务守恒
            for _ in range(10):
                async with mgr.session_factory() as sess:
                    ag = await sess.get(Agent, hosted_agent_id)
                    assert ag is not None
                    try:
                        used = await billing.settle_usage(
                            sess,
                            agent=ag,
                            request_id=f"req_conc_{idx}",
                            model_name="deepseek-chat",
                            prompt_tokens=100,
                            completion_tokens=50,
                            credits_cost=cost_each,
                        )
                        await sess.commit()
                        return used
                    except OperationalError:
                        await sess.rollback()
                        await asyncio.sleep(0.01)
            raise AssertionError("SQLite 并发事务持续锁冲突未能完成")

        results = await asyncio.gather(*(_deduct_once(i) for i in range(worker_count)))
        assert sum(results) == worker_count * cost_each

        async with mgr.session_factory() as db:
            acct = await db.get(CreditAccount, ws_id)
            assert acct is not None
            # 初始 50 月赠 + 500 加油包，共扣 120 -> 月赠清零，加油包剩 430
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

        # 同 request_id 重放：返回原已扣点数，不重复扣减，不递增 lock_version
        async with mgr.session_factory() as db:
            ag = await db.get(Agent, hosted_agent_id)
            assert ag is not None
            replayed = await billing.settle_usage(
                db,
                agent=ag,
                request_id="req_conc_0",
                model_name="deepseek-chat",
                prompt_tokens=100,
                completion_tokens=50,
                credits_cost=cost_each,
            )
            await db.commit()
            assert replayed == cost_each

        async with mgr.session_factory() as db:
            acct = await db.get(CreditAccount, ws_id)
            assert acct is not None
            assert acct.monthly_balance == 0
            assert acct.pack_balance == 550 - worker_count * cost_each
            assert acct.lock_version == worker_count

        # BYOK 审计结算重复 request_id 同样保持幂等
        async with mgr.session_factory() as db:
            b_ag = await db.get(Agent, byok_agent_id)
            assert b_ag is not None
            assert (
                await billing.settle_usage(
                    db,
                    agent=b_ag,
                    request_id="req_byok_dup",
                    model_name="deepseek-chat",
                    prompt_tokens=20,
                    completion_tokens=10,
                    credits_cost=5,
                )
                == 0
            )
            assert (
                await billing.settle_usage(
                    db,
                    agent=b_ag,
                    request_id="req_byok_dup",
                    model_name="deepseek-chat",
                    prompt_tokens=20,
                    completion_tokens=10,
                    credits_cost=5,
                )
                == 0
            )
            await db.commit()
            byok_ledgers = list(
                (
                    await db.execute(
                        select(CreditLedger).where(
                            CreditLedger.workspace_id == ws_id,
                            CreditLedger.change_type == "BYOK_AUDIT",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(byok_ledgers) == 1
    finally:
        await mgr.dispose()


@pytest.mark.asyncio
async def test_settle_usage_cas_retry_succeeds_and_conflict_exhausted(
    db_manager: DatabaseManager,
) -> None:
    """验证真实 CAS 冲突时自动 expire/重读重试无丢更新，超过 5 次冲突抛 409 CONFLICT。"""
    billing = BillingService()

    async with db_manager.session_factory() as db:
        ws = Workspace(name="CAS重试空间", blade_tenant_id="000000", owner_blade_user_id=81002)
        db.add(ws)
        await db.flush()
        agent = Agent(
            workspace_id=ws.id,
            name="CAS托管Agent",
            billing_mode="hosted",
            model_name="deepseek-chat",
        )
        db.add(agent)
        db.add(
            CreditAccount(
                workspace_id=ws.id,
                monthly_balance=100,
                monthly_expires_at=utc_now() + timedelta(days=30),
                pack_balance=50,
                lock_version=0,
            )
        )
        await db.commit()
        ws_id = ws.id
        agent_id = agent.id

    # 场景 1：前两次 CAS 更新前被并发写手抢先扣减 10 点并推进 lock_version，第 3 次成功且无丢更新
    async with db_manager.session_factory() as db:
        agent_obj = await db.get(Agent, agent_id)
        assert agent_obj is not None

        orig_execute = db.execute
        cas_attempts = 0

        async def _racing_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal cas_attempts
            if isinstance(stmt, Update) and getattr(stmt.table, "name", "") == "credit_accounts":
                cas_attempts += 1
                if cas_attempts <= 2:
                    # 模拟另一并发事务抢先扣 10 点并推进 lock_version，使本次 CAS rowcount == 0
                    await orig_execute(
                        text(
                            "UPDATE credit_accounts "
                            "SET monthly_balance = monthly_balance - 10, "
                            "    lock_version = lock_version + 1 "
                            "WHERE workspace_id = :ws_id"
                        ),
                        {"ws_id": ws_id},
                    )
            return await orig_execute(stmt, *args, **kwargs)

        with patch.object(db, "execute", side_effect=_racing_execute):
            used = await billing.settle_usage(
                db,
                agent=agent_obj,
                request_id="req_cas_retry_ok",
                model_name="deepseek-chat",
                prompt_tokens=50,
                completion_tokens=20,
                credits_cost=15,
            )
            await db.commit()

        assert used == 15
        assert cas_attempts == 3

    async with db_manager.session_factory() as db:
        acct = await db.get(CreditAccount, ws_id)
        assert acct is not None
        # 100 - 10(并发1) - 10(并发2) - 15(本次) = 65，lock_version = 3
        assert acct.monthly_balance == 65
        assert acct.pack_balance == 50
        assert acct.lock_version == 3

    # 场景 2：持续冲突超过 5 次 -> 抛出 AppError(ErrorCode.CONFLICT, http_status=409)
    async with db_manager.session_factory() as db:
        agent_obj = await db.get(Agent, agent_id)
        assert agent_obj is not None
        orig_execute = db.execute
        conflict_attempts = 0

        async def _always_conflict_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal conflict_attempts
            if isinstance(stmt, Update) and getattr(stmt.table, "name", "") == "credit_accounts":
                conflict_attempts += 1
                fake_res = MagicMock()
                fake_res.rowcount = 0
                return fake_res
            return await orig_execute(stmt, *args, **kwargs)

        with patch.object(db, "execute", side_effect=_always_conflict_execute):
            with pytest.raises(AppError) as exc_info:
                await billing.settle_usage(
                    db,
                    agent=agent_obj,
                    request_id="req_cas_exhausted",
                    model_name="deepseek-chat",
                    prompt_tokens=10,
                    completion_tokens=10,
                    credits_cost=5,
                )

        assert exc_info.value.code == ErrorCode.CONFLICT
        assert exc_info.value.http_status == 409
        assert conflict_attempts == 5

    # 场景 3：极端并发下绕过初查后触发 CreditLedger 唯一键冲突 -> Savepoint 回滚本次扣点，不发生双扣
    async with db_manager.session_factory() as db:
        agent_obj = await db.get(Agent, agent_id)
        assert agent_obj is not None
        orig_find_ledger = billing._find_ledger
        skipped_first_ledger_check = False

        async def _bypass_first_ledger_check(*args: Any, **kwargs: Any) -> CreditLedger | None:
            nonlocal skipped_first_ledger_check
            if not skipped_first_ledger_check:
                skipped_first_ledger_check = True
                return None
            return await orig_find_ledger(*args, **kwargs)

        with patch.object(billing, "_find_ledger", side_effect=_bypass_first_ledger_check):
            replayed_cost = await billing.settle_usage(
                db,
                agent=agent_obj,
                request_id="req_cas_retry_ok",
                model_name="deepseek-chat",
                prompt_tokens=50,
                completion_tokens=20,
                credits_cost=15,
            )
            await db.commit()

        assert replayed_cost == 15

    async with db_manager.session_factory() as db:
        acct = await db.get(CreditAccount, ws_id)
        assert acct is not None
        # Savepoint 已同时回滚 CAS 余额更新，余额仍严格保持 65 且 lock_version 仍为 3
        assert acct.monthly_balance == 65
        assert acct.pack_balance == 50
        assert acct.lock_version == 3


@pytest.mark.asyncio
async def test_get_or_create_credit_account_recovers_from_integrity_error(
    db_manager: DatabaseManager,
) -> None:
    """验证首次并发初始化 CreditAccount 触发主键冲突时，Savepoint 回滚后可重读返回。"""
    billing = BillingService()

    async with db_manager.session_factory() as db:
        ws = Workspace(name="初始化竞态空间", blade_tenant_id="000000", owner_blade_user_id=81004)
        db.add(ws)
        await db.flush()
        db.add(CreditAccount(workspace_id=ws.id, monthly_balance=88, pack_balance=12))
        await db.commit()
        ws_id = ws.id

    async with db_manager.session_factory() as db:
        orig_get = db.get
        first_call = True

        async def _miss_first_get(entity: Any, ident: Any, **kwargs: Any) -> Any:
            nonlocal first_call
            if first_call and entity is CreditAccount:
                first_call = False
                return None
            return await orig_get(entity, ident, **kwargs)

        with patch.object(db, "get", side_effect=_miss_first_get):
            acct = await billing._get_or_create_credit_account(db, ws_id)

        assert acct.workspace_id == ws_id
        assert acct.monthly_balance == 88
        assert acct.pack_balance == 12
        await db.commit()


@pytest.mark.asyncio
async def test_grant_credits_idempotent_and_cas_retry(db_manager: DatabaseManager) -> None:
    """验证 _grant_credits 具备幂等账本去重与 CAS 并发冲突重试能力。"""
    billing = BillingService()

    async with db_manager.session_factory() as db:
        ws = Workspace(name="入账CAS空间", blade_tenant_id="000000", owner_blade_user_id=81003)
        db.add(ws)
        await db.commit()
        ws_id = ws.id

    async with db_manager.session_factory() as db:
        await billing._grant_credits(
            db,
            workspace_id=ws_id,
            request_id="grant_dup_1",
            change_type="GRANT_PACK",
            delta_pack=1000,
        )
        # 同 request_id 重复入账 -> 幂等跳过
        await billing._grant_credits(
            db,
            workspace_id=ws_id,
            request_id="grant_dup_1",
            change_type="GRANT_PACK",
            delta_pack=1000,
        )
        await db.commit()

    async with db_manager.session_factory() as db:
        orig_execute = db.execute
        attempts = 0

        async def _once_conflict_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal attempts
            if isinstance(stmt, Update) and getattr(stmt.table, "name", "") == "credit_accounts":
                attempts += 1
                if attempts == 1:
                    await orig_execute(
                        text(
                            "UPDATE credit_accounts "
                            "SET pack_balance = pack_balance + 200, "
                            "    lock_version = lock_version + 1 "
                            "WHERE workspace_id = :ws_id"
                        ),
                        {"ws_id": ws_id},
                    )
            return await orig_execute(stmt, *args, **kwargs)

        with patch.object(db, "execute", side_effect=_once_conflict_execute):
            await billing._grant_credits(
                db,
                workspace_id=ws_id,
                request_id="grant_cas_2",
                change_type="GRANT_PACK",
                delta_pack=300,
            )
            await db.commit()

        assert attempts == 2

    async with db_manager.session_factory() as db:
        acct = await db.get(CreditAccount, ws_id)
        assert acct is not None
        assert acct.pack_balance == 1000 + 200 + 300


@pytest.mark.asyncio
async def test_submit_fulfillment_integrity_error_replay_and_conflict(tmp_path: Path) -> None:
    """验证 submit_fulfillment 并发插入触发 IntegrityError 时同参回放、异参抛 409 且撤销副作用。"""
    mgr = await _create_file_db(tmp_path, "fulfillment_race.db")
    billing = BillingService()
    try:
        async with mgr.session_factory() as db:
            db.add(
                EntitlementVersion(
                    version_id="pack_10k",
                    blade_tenant_id="000000",
                    title="测试点数包 1 万点",
                    plan_kind="credit_pack",
                    quota_spec_json={"credits": 10000},
                    max_quantity=10,
                    sales_enabled=True,
                )
            )
            await db.commit()

        base_input = FulfillmentSubmitInput(
            blade_tenant_id="000000",
            fulfillment_id="ful_race_001",
            order_id="ord_race_001",
            buyer_id="82001",
            version_id="pack_10k",
            quantity=1,
            product_id="prod_pack",
        )

        # 请求 A 正常先完成履约
        async with mgr.session_factory() as db_a:
            first_rec = await billing.submit_fulfillment(db_a, base_input)
            assert first_rec.status == "DELIVERED"

        # 构造模拟 TOCTOU 窗口的助手：仅让首次按 fulfillment_id 查重返回 None，
        # 使请求 B 真实执行到 commit() 触发数据库唯一约束 IntegrityError
        async def _run_toctou_race(inp: FulfillmentSubmitInput) -> FulfillmentRecord:
            async with mgr.session_factory() as db_b:
                orig_execute = db_b.execute
                bypassed_initial_check = False

                async def _bypass_first_lookup(stmt: Any, *args: Any, **kwargs: Any) -> Any:
                    nonlocal bypassed_initial_check
                    if (
                        not bypassed_initial_check
                        and "fulfillment_records" in str(stmt)
                        and str(stmt).lstrip().upper().startswith("SELECT")
                    ):
                        bypassed_initial_check = True
                        empty_res = MagicMock()
                        empty_res.scalar_one_or_none.return_value = None
                        return empty_res
                    return await orig_execute(stmt, *args, **kwargs)

                with patch.object(db_b, "execute", side_effect=_bypass_first_lookup):
                    return await billing.submit_fulfillment(db_b, inp)

        # 1. 同参并发插入触发 IntegrityError -> rollback 后精准回放原记录
        replayed = await _run_toctou_race(base_input)
        assert replayed.id == first_rec.id
        assert replayed.resource_id == first_rec.resource_id
        assert replayed.status == "DELIVERED"

        # 确认未因并发重投导致重复加点
        async with mgr.session_factory() as db_check:
            ws = (
                await db_check.execute(
                    select(Workspace).where(
                        Workspace.blade_tenant_id == "000000",
                        Workspace.owner_blade_user_id == 82001,
                    )
                )
            ).scalar_one()
            acct = await db_check.get(CreditAccount, ws.id)
            assert acct is not None
            assert acct.pack_balance == 10000

        # 2. 同 fulfillment_id 异参并发插入触发 IntegrityError -> 抛 FulfillmentConflictError(409)
        tampered_input = FulfillmentSubmitInput(
            blade_tenant_id="000000",
            fulfillment_id="ful_race_001",
            order_id="ord_race_001",
            buyer_id="82001",
            version_id="pack_10k",
            quantity=3,
            product_id="prod_pack",
        )
        with pytest.raises(FulfillmentConflictError) as conflict_exc:
            await _run_toctou_race(tampered_input)
        assert conflict_exc.value.http_status == 409
        assert conflict_exc.value.code == ErrorCode.FULFILLMENT_CONFLICT

        # 确认异参冲突回滚后余额依然保持 10000 未被污染
        async with mgr.session_factory() as db_check2:
            acct2 = await db_check2.get(CreditAccount, ws.id)
            assert acct2 is not None
            assert acct2.pack_balance == 10000
    finally:
        await mgr.dispose()


@pytest.mark.asyncio
async def test_workspace_partial_unique_index_and_conversation_idempotency(
    db_manager: DatabaseManager,
) -> None:
    """验证 Workspace 部分唯一索引禁止活跃重复、允许软删重建，及会话插入冲突幂等重查。"""
    # 1. 创建活跃 Workspace
    async with db_manager.session_factory() as db:
        ws1 = Workspace(
            name="商家默认空间",
            blade_tenant_id="000000",
            owner_blade_user_id=83001,
            is_deleted=0,
        )
        db.add(ws1)
        await db.commit()
        ws1_id = ws1.id

    # 2. 同租户同用户重复创建活跃 Workspace -> 触发部分唯一索引 IntegrityError
    async with db_manager.session_factory() as db:
        db.add(
            Workspace(
                name="重复活跃空间",
                blade_tenant_id="000000",
                owner_blade_user_id=83001,
                is_deleted=0,
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

    # 3. 不同租户同用户允许创建活跃 Workspace
    async with db_manager.session_factory() as db:
        other_tenant_ws = Workspace(
            name="其他租户空间",
            blade_tenant_id="000001",
            owner_blade_user_id=83001,
            is_deleted=0,
        )
        db.add(other_tenant_ws)
        await db.commit()

    # 4. 软删旧 Workspace 后允许重建新的活跃 Workspace
    async with db_manager.session_factory() as db:
        old_ws = await db.get(Workspace, ws1_id)
        assert old_ws is not None
        old_ws.is_deleted = 1
        await db.commit()

    async with db_manager.session_factory() as db:
        rebuilt_ws = Workspace(
            name="重建后的空间",
            blade_tenant_id="000000",
            owner_blade_user_id=83001,
            is_deleted=0,
        )
        db.add(rebuilt_ws)
        await db.commit()
        rebuilt_ws_id = rebuilt_ws.id
        assert rebuilt_ws_id != ws1_id

    # 5. 验证 _get_or_create_conversation 在 Savepoint 内捕获 IntegrityError 后重查返回
    async with db_manager.session_factory() as db:
        agent = Agent(
            workspace_id=rebuilt_ws_id,
            name="会话幂等测试 Agent",
            billing_mode="hosted",
            model_name="deepseek-chat",
        )
        db.add(agent)
        await db.flush()
        existing_conv = Conversation(
            workspace_id=rebuilt_ws_id,
            agent_id=agent.id,
            channel_type="open_api",
            external_conv_id="conv_race_01",
            end_user_id="buyer_01",
            mode="ai",
        )
        db.add(existing_conv)
        await db.commit()
        agent_id = agent.id
        existing_conv_id = existing_conv.id

    runner = EcommerceCSAgentRunner(
        billing=BillingService(),
        model_gateway=MagicMock(),
        retriever=MagicMock(),
        tool_executor=MagicMock(),
        guardrail=EcommerceGuardrail(),
    )
    chat_inp = ChatInput(
        workspace_id=rebuilt_ws_id,
        agent_id=agent_id,
        channel_type="open_api",
        external_conv_id="conv_race_01",
        end_user_id="buyer_01",
        text="你好",
    )

    async with db_manager.session_factory() as db:
        agent_obj = await db.get(Agent, agent_id)
        assert agent_obj is not None
        orig_execute = db.execute
        bypassed = False

        async def _bypass_initial_conv_select(stmt: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal bypassed
            if not bypassed and "conversations" in str(stmt):
                bypassed = True
                empty_res = MagicMock()
                empty_res.scalar_one_or_none.return_value = None
                return empty_res
            return await orig_execute(stmt, *args, **kwargs)

        with patch.object(db, "execute", side_effect=_bypass_initial_conv_select):
            conv = await runner._get_or_create_conversation(db, agent_obj, chat_inp)

        assert conv.id == existing_conv_id
        # 确认外部事务完好未损坏，可以继续写入和提交
        await db.commit()


@pytest.mark.asyncio
async def test_snowflake_node_allocation_no_collision_and_monotonic() -> None:
    """验证容器多副本节点分配无 PID=1 碰撞、Redis 分配与降级、多节点零碰撞及 10,000 ID 严格递增。"""
    # 1. 模拟 Docker/K8s 多副本均为 PID=1，不同容器标识散列到不同节点号
    container_nodes = {
        _derive_fallback_node_id(
            hostname=f"agent-api-pod-{i}",
            local_ip=f"10.0.0.{i + 1}",
            pid=1,
            boot_uuid=f"boot-uuid-{i}",
        )
        for i in range(16)
    }
    assert all(0 <= nid < 1024 for nid in container_nodes)
    assert len(container_nodes) > 10

    # 2. 显式节点号直接生效且编码进雪花 ID 的 10 位节点段
    node_explicit = await init_snowflake_from_redis(
        "redis://127.0.0.1:1/0",
        "agent-platform",
        explicit_node_id=77,
    )
    assert node_explicit == 77
    sid = generate_id()
    assert ((sid >> 12) & 0x3FF) == 77

    # 3. Redis 原子 INCR 正常分配并按 1024 取模
    mock_redis = AsyncMock()
    mock_redis.incr = AsyncMock(return_value=1025)
    mock_redis.aclose = AsyncMock()
    with patch("core.ids.aioredis.from_url", return_value=mock_redis):
        node_redis = await init_snowflake_from_redis("redis://localhost:6379/0", "agent-platform")
    assert node_redis == 1
    mock_redis.incr.assert_awaited_once_with("agent_platform:snowflake:node:agent-platform")
    mock_redis.aclose.assert_awaited_once()

    # 4. Redis 不可用时安全降级到本地哈希兜底，不抛异常
    broken_redis = AsyncMock()
    broken_redis.incr = AsyncMock(side_effect=ConnectionError("redis unreachable"))
    broken_redis.aclose = AsyncMock()
    with patch("core.ids.aioredis.from_url", return_value=broken_redis):
        node_fallback = await init_snowflake_from_redis(
            "redis://localhost:6379/0", "agent-platform"
        )
    assert 0 <= node_fallback < 1024
    broken_redis.aclose.assert_awaited_once()

    # 恢复默认全局节点初始化
    init_snowflake(None)

    # 5. 多节点并发生成互不碰撞
    gen_a = SnowflakeGenerator(node_id=11)
    gen_b = SnowflakeGenerator(node_id=22)
    gen_c = SnowflakeGenerator(node_id=33)

    def _batch(gen: SnowflakeGenerator, n: int) -> list[int]:
        return [gen.next_id() for _ in range(n)]

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_a = pool.submit(_batch, gen_a, 2000)
        f_b = pool.submit(_batch, gen_b, 2000)
        f_c = pool.submit(_batch, gen_c, 2000)
        all_multi = f_a.result() + f_b.result() + f_c.result()

    assert len(set(all_multi)) == 6000

    # 6. 单节点批量生成 10,000 个雪花 ID：全部唯一且严格单调递增
    gen_single = SnowflakeGenerator(node_id=9)
    ids = [gen_single.next_id() for _ in range(10_000)]
    assert len(set(ids)) == 10_000
    assert all(ids[i] < ids[i + 1] for i in range(len(ids) - 1))

    # 7. 时钟回拨保护：时间短暂回退仍保证单调递增与唯一
    base_sec = 1_750_000_000.0
    fake_times = iter([base_sec, base_sec - 0.05, base_sec - 0.02, base_sec + 0.01])
    gen_clock = SnowflakeGenerator(node_id=5)
    with patch("core.ids.time.time", side_effect=lambda: next(fake_times)):
        clock_ids = [gen_clock.next_id() for _ in range(4)]
    assert len(set(clock_ids)) == 4
    assert all(clock_ids[i] < clock_ids[i + 1] for i in range(len(clock_ids) - 1))
