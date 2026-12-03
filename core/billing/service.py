"""商城履约幂等执行、双模权益校验（Hosted 点数 + BYOK 订阅）与点数账本服务。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import (
    Agent,
    CreditAccount,
    CreditLedger,
    EntitlementVersion,
    FulfillmentRecord,
    WorkspaceSubscription,
    utc_now,
)
from core.errors import AppError, ErrorCode
from core.metrics import record_billing_blocked
from core.security.crypto import sha256_hex
from core.tenancy.auth import get_or_create_owner_workspace

_CAS_MAX_RETRIES = 5


def _as_utc(dt: datetime | None) -> datetime | None:
    """统一处理 PostgreSQL（带时区）与 SQLite（无时区）的时间比较。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class FulfillmentConflictError(AppError):
    """相同 fulfillment_id 但请求参数不一致时抛出（映射 409 / gRPC AlreadyExists）。"""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(ErrorCode.FULFILLMENT_CONFLICT, message, http_status=409)


class BillingBlockedError(AppError):
    """计费或订阅校验未通过时抛出（映射 402 Payment Required）。"""

    def __init__(self, code: ErrorCode | str, message: str | None = None) -> None:
        super().__init__(code, message, http_status=402)
        record_billing_blocked(self.code)


@dataclass(frozen=True)
class FulfillmentSubmitInput:
    """内部履约执行入参（由 Go Fulfillment Bridge 转发）。"""

    blade_tenant_id: str
    fulfillment_id: str
    order_id: str
    buyer_id: str
    version_id: str
    quantity: int
    product_id: str = ""


def _compute_request_digest(inp: FulfillmentSubmitInput) -> str:
    payload = json.dumps(
        {
            "order_id": inp.order_id,
            "buyer_id": inp.buyer_id,
            "version_id": inp.version_id,
            "quantity": inp.quantity,
            "product_id": inp.product_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256_hex(payload)


class BillingService:
    """双模计费与商城履约核心服务。"""

    async def list_entitlement_versions(
        self,
        db: AsyncSession,
        *,
        blade_tenant_id: str,
        current: int = 1,
        size: int = 20,
    ) -> tuple[list[EntitlementVersion], int]:
        page = max(1, current)
        page_size = min(100, max(1, size))
        base_where = (
            EntitlementVersion.blade_tenant_id == blade_tenant_id,
            EntitlementVersion.sales_enabled.is_(True),
        )
        total = (
            await db.execute(
                select(func.count()).select_from(EntitlementVersion).where(*base_where)
            )
        ).scalar_one()
        stmt = (
            select(EntitlementVersion)
            .where(*base_where)
            .order_by(EntitlementVersion.created_at.asc(), EntitlementVersion.version_id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        records = list((await db.execute(stmt)).scalars().all())
        return records, int(total)

    async def get_entitlement_version(
        self,
        db: AsyncSession,
        *,
        blade_tenant_id: str,
        version_id: str,
    ) -> EntitlementVersion | None:
        stmt = select(EntitlementVersion).where(
            EntitlementVersion.blade_tenant_id == blade_tenant_id,
            EntitlementVersion.version_id == version_id,
        )
        return (await db.execute(stmt)).scalar_one_or_none()

    async def submit_fulfillment(
        self,
        db: AsyncSession,
        inp: FulfillmentSubmitInput,
    ) -> FulfillmentRecord:
        """按 (blade_tenant_id, fulfillment_id) 幂等执行履约开通或回放。"""
        digest = _compute_request_digest(inp)
        existing_stmt = select(FulfillmentRecord).where(
            FulfillmentRecord.blade_tenant_id == inp.blade_tenant_id,
            FulfillmentRecord.fulfillment_id == inp.fulfillment_id,
        )
        existing = (await db.execute(existing_stmt)).scalar_one_or_none()
        if existing is not None:
            if existing.request_digest != digest:
                raise FulfillmentConflictError("同一 fulfillment_id 携带了不同的请求参数")
            return existing

        version = await self.get_entitlement_version(
            db, blade_tenant_id=inp.blade_tenant_id, version_id=inp.version_id
        )
        failure_code = ""
        buyer_int: int | None = None
        if version is None:
            failure_code = "VERSION_NOT_FOUND"
        elif not version.sales_enabled:
            failure_code = "VERSION_DISABLED"
        elif inp.quantity < 1 or inp.quantity > version.max_quantity:
            failure_code = "QUANTITY_OUT_OF_RANGE"
        else:
            try:
                buyer_int = int(inp.buyer_id)
            except ValueError:
                failure_code = "INVALID_BUYER_ID"

        if failure_code:
            rec = FulfillmentRecord(
                blade_tenant_id=inp.blade_tenant_id,
                fulfillment_id=inp.fulfillment_id,
                order_id=inp.order_id,
                buyer_id=inp.buyer_id,
                version_id=inp.version_id,
                quantity=inp.quantity,
                product_id=inp.product_id,
                request_digest=digest,
                status="NOT_DELIVERED",
                failure_code=failure_code,
            )
            return await self._commit_fulfillment_record(db, rec, expected_digest=digest)

        if version is None or buyer_int is None:
            raise AppError(ErrorCode.VERSION_NOT_FOUND, http_status=404)
        workspace = await get_or_create_owner_workspace(
            db,
            blade_tenant_id=inp.blade_tenant_id,
            blade_user_id=buyer_int,
        )
        spec: dict[str, Any] = version.quota_spec_json or {}
        now = utc_now()
        resource_id = f"ws:{workspace.id}"

        if version.plan_kind in ("byok_sub", "hosted_sub"):
            duration_days = max(1, int(spec.get("duration_days", 30))) * inp.quantity
            sub_stmt = (
                select(WorkspaceSubscription)
                .where(
                    WorkspaceSubscription.workspace_id == workspace.id,
                    WorkspaceSubscription.plan_kind == version.plan_kind,
                    WorkspaceSubscription.status == 1,
                )
                .order_by(WorkspaceSubscription.expires_at.desc())
            )
            active_sub = (await db.execute(sub_stmt)).scalars().first()
            if active_sub is not None and (_as_utc(active_sub.expires_at) or now) > now:
                base_time = _as_utc(active_sub.expires_at) or now
                active_sub.expires_at = base_time + timedelta(days=duration_days)
                active_sub.version_id = version.version_id
                active_sub.quota_spec_json = spec
                resource_id = f"sub:{active_sub.id}"
                new_expires = active_sub.expires_at
            else:
                new_expires = now + timedelta(days=duration_days)
                sub = WorkspaceSubscription(
                    workspace_id=workspace.id,
                    plan_kind=version.plan_kind,
                    version_id=version.version_id,
                    quota_spec_json=spec,
                    starts_at=now,
                    expires_at=new_expires,
                    status=1,
                )
                db.add(sub)
                await db.flush()
                resource_id = f"sub:{sub.id}"

            monthly_credits = int(spec.get("credits", 0)) * inp.quantity
            if version.plan_kind == "hosted_sub" and monthly_credits > 0:
                await self._grant_credits(
                    db,
                    workspace_id=workspace.id,
                    request_id=inp.fulfillment_id,
                    change_type="GRANT_SUB",
                    delta_monthly=monthly_credits,
                    monthly_expires_at=new_expires,
                )

        elif version.plan_kind == "credit_pack":
            pack_credits = int(spec.get("credits", 0)) * inp.quantity
            if pack_credits <= 0:
                rec = FulfillmentRecord(
                    blade_tenant_id=inp.blade_tenant_id,
                    fulfillment_id=inp.fulfillment_id,
                    order_id=inp.order_id,
                    buyer_id=inp.buyer_id,
                    version_id=inp.version_id,
                    quantity=inp.quantity,
                    product_id=inp.product_id,
                    request_digest=digest,
                    status="NOT_DELIVERED",
                    failure_code="INVALID_CREDIT_SPEC",
                )
                return await self._commit_fulfillment_record(db, rec, expected_digest=digest)
            await self._grant_credits(
                db,
                workspace_id=workspace.id,
                request_id=inp.fulfillment_id,
                change_type="GRANT_PACK",
                delta_pack=pack_credits,
            )
            resource_id = f"credits:{workspace.id}"
        else:
            rec = FulfillmentRecord(
                blade_tenant_id=inp.blade_tenant_id,
                fulfillment_id=inp.fulfillment_id,
                order_id=inp.order_id,
                buyer_id=inp.buyer_id,
                version_id=inp.version_id,
                quantity=inp.quantity,
                product_id=inp.product_id,
                request_digest=digest,
                status="NOT_DELIVERED",
                failure_code="UNSUPPORTED_PLAN_KIND",
            )
            return await self._commit_fulfillment_record(db, rec, expected_digest=digest)

        rec = FulfillmentRecord(
            blade_tenant_id=inp.blade_tenant_id,
            fulfillment_id=inp.fulfillment_id,
            order_id=inp.order_id,
            buyer_id=inp.buyer_id,
            version_id=inp.version_id,
            quantity=inp.quantity,
            product_id=inp.product_id,
            request_digest=digest,
            status="DELIVERED",
            resource_id=resource_id,
        )
        return await self._commit_fulfillment_record(db, rec, expected_digest=digest)

    async def _commit_fulfillment_record(
        self,
        db: AsyncSession,
        rec: FulfillmentRecord,
        *,
        expected_digest: str,
    ) -> FulfillmentRecord:
        """提交履约记录；并发唯一键冲突时回滚整个事务并按 (tenant, fulfillment_id) 重查。"""
        blade_tenant_id = rec.blade_tenant_id
        fulfillment_id = rec.fulfillment_id
        db.add(rec)
        try:
            await db.commit()
        except IntegrityError as exc:
            # 回滚当前事务以撤销本次并发插入期间产生的订阅/点数等副作用，再读取已落库记录
            await db.rollback()
            existing_stmt = select(FulfillmentRecord).where(
                FulfillmentRecord.blade_tenant_id == blade_tenant_id,
                FulfillmentRecord.fulfillment_id == fulfillment_id,
            )
            existing = (await db.execute(existing_stmt)).scalar_one_or_none()
            if existing is None:
                raise
            if existing.request_digest != expected_digest:
                raise FulfillmentConflictError("同一 fulfillment_id 携带了不同的请求参数") from exc
            return existing
        await db.refresh(rec)
        return rec

    async def get_fulfillment(
        self,
        db: AsyncSession,
        *,
        blade_tenant_id: str,
        fulfillment_id: str,
        buyer_id: str,
    ) -> FulfillmentRecord | None:
        stmt = select(FulfillmentRecord).where(
            FulfillmentRecord.blade_tenant_id == blade_tenant_id,
            FulfillmentRecord.fulfillment_id == fulfillment_id,
            FulfillmentRecord.buyer_id == buyer_id,
        )
        return (await db.execute(stmt)).scalar_one_or_none()

    async def _get_or_create_credit_account(
        self, db: AsyncSession, workspace_id: int
    ) -> CreditAccount:
        acct = await db.get(CreditAccount, workspace_id, populate_existing=True)
        if acct is not None:
            return acct
        try:
            async with db.begin_nested():
                acct = CreditAccount(workspace_id=workspace_id, monthly_balance=0, pack_balance=0)
                db.add(acct)
                await db.flush()
            return acct
        except IntegrityError:
            acct = await db.get(CreditAccount, workspace_id, populate_existing=True)
            if acct is None:
                raise
            return acct

    async def _find_ledger(
        self,
        db: AsyncSession,
        *,
        workspace_id: int,
        request_id: str,
        change_type: str,
    ) -> CreditLedger | None:
        stmt = select(CreditLedger).where(
            CreditLedger.workspace_id == workspace_id,
            CreditLedger.request_id == request_id,
            CreditLedger.change_type == change_type,
        )
        return (await db.execute(stmt)).scalar_one_or_none()

    async def _grant_credits(
        self,
        db: AsyncSession,
        *,
        workspace_id: int,
        request_id: str,
        change_type: str,
        delta_monthly: int = 0,
        delta_pack: int = 0,
        monthly_expires_at: datetime | None = None,
    ) -> None:
        existing = await self._find_ledger(
            db,
            workspace_id=workspace_id,
            request_id=request_id,
            change_type=change_type,
        )
        if existing is not None:
            return

        for _ in range(_CAS_MAX_RETRIES):
            acct = await self._get_or_create_credit_account(db, workspace_id)
            now = utc_now()
            expected_version = acct.lock_version
            new_monthly = acct.monthly_balance
            new_monthly_expires_at = acct.monthly_expires_at
            if delta_monthly > 0:
                if (
                    new_monthly_expires_at is not None
                    and (_as_utc(new_monthly_expires_at) or now) <= now
                ):
                    new_monthly = 0
                new_monthly += delta_monthly
                if monthly_expires_at is not None:
                    new_monthly_expires_at = monthly_expires_at
            new_pack = acct.pack_balance + (delta_pack if delta_pack > 0 else 0)

            try:
                async with db.begin_nested():
                    update_stmt = (
                        update(CreditAccount)
                        .where(
                            CreditAccount.workspace_id == workspace_id,
                            CreditAccount.lock_version == expected_version,
                        )
                        .values(
                            monthly_balance=new_monthly,
                            monthly_expires_at=new_monthly_expires_at,
                            pack_balance=new_pack,
                            lock_version=CreditAccount.lock_version + 1,
                            updated_at=now,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    res = cast(CursorResult[Any], await db.execute(update_stmt))
                    if res.rowcount == 1:
                        db.add(
                            CreditLedger(
                                workspace_id=workspace_id,
                                request_id=request_id,
                                change_type=change_type,
                                delta_monthly=delta_monthly,
                                delta_pack=delta_pack,
                            )
                        )
                        await db.flush()
                        committed = True
                    else:
                        committed = False
            except IntegrityError:
                # Savepoint 已同时回滚余额更新与重复账本写入，按幂等重查返回
                existing = await self._find_ledger(
                    db,
                    workspace_id=workspace_id,
                    request_id=request_id,
                    change_type=change_type,
                )
                if existing is not None:
                    return
                raise

            if committed:
                await db.refresh(acct)
                return

            existing = await self._find_ledger(
                db,
                workspace_id=workspace_id,
                request_id=request_id,
                change_type=change_type,
            )
            if existing is not None:
                return
            db.expire(acct)

        raise AppError(ErrorCode.CONFLICT, "点数账户并发冲突，请重试", http_status=409)

    async def assert_can_execute(self, db: AsyncSession, agent: Agent) -> None:
        """执行前双模闸门检查：Hosted 查可用点数，BYOK 查生效订阅与密钥绑定。"""
        now = utc_now()
        if agent.billing_mode == "byok":
            if agent.byok_key_id is None:
                raise BillingBlockedError(ErrorCode.BYOK_KEY_MISSING)
            stmt = (
                select(WorkspaceSubscription)
                .where(
                    WorkspaceSubscription.workspace_id == agent.workspace_id,
                    WorkspaceSubscription.plan_kind == "byok_sub",
                    WorkspaceSubscription.status == 1,
                )
                .order_by(WorkspaceSubscription.expires_at.desc())
            )
            sub = (await db.execute(stmt)).scalars().first()
            if sub is None or (_as_utc(sub.expires_at) or now) <= now:
                raise BillingBlockedError(ErrorCode.BYOK_SUBSCRIPTION_EXPIRED)
            return

        if agent.billing_mode == "hosted":
            acct = await self._get_or_create_credit_account(db, agent.workspace_id)
            effective_monthly = (
                acct.monthly_balance
                if acct.monthly_expires_at is None
                or (_as_utc(acct.monthly_expires_at) or now) > now
                else 0
            )
            if effective_monthly + acct.pack_balance <= 0:
                raise BillingBlockedError(ErrorCode.HOSTED_CREDITS_EXHAUSTED)
            return

        raise BillingBlockedError(
            ErrorCode.UNSUPPORTED_BILLING_MODE, f"不支持的计费模式: {agent.billing_mode}"
        )

    async def settle_usage(
        self,
        db: AsyncSession,
        *,
        agent: Agent,
        request_id: str,
        model_name: str,
        prompt_tokens: int,
        completion_tokens: int,
        credits_cost: int,
    ) -> int:
        """按实际用量结算：BYOK 仅记录审计账本（扣点=0），Hosted 经 CAS 优先扣月赠再扣加油包。"""
        if agent.billing_mode == "byok":
            existing = await self._find_ledger(
                db,
                workspace_id=agent.workspace_id,
                request_id=request_id,
                change_type="BYOK_AUDIT",
            )
            if existing is not None:
                return 0
            try:
                async with db.begin_nested():
                    db.add(
                        CreditLedger(
                            workspace_id=agent.workspace_id,
                            request_id=request_id,
                            change_type="BYOK_AUDIT",
                            delta_monthly=0,
                            delta_pack=0,
                            model_name=model_name,
                            prompt_tokens=prompt_tokens,
                            completion_tokens=completion_tokens,
                        )
                    )
                    await db.flush()
            except IntegrityError:
                existing = await self._find_ledger(
                    db,
                    workspace_id=agent.workspace_id,
                    request_id=request_id,
                    change_type="BYOK_AUDIT",
                )
                if existing is None:
                    raise
            return 0

        existing = await self._find_ledger(
            db,
            workspace_id=agent.workspace_id,
            request_id=request_id,
            change_type="CONSUME",
        )
        if existing is not None:
            return abs(existing.delta_monthly) + abs(existing.delta_pack)

        cost = max(0, credits_cost)
        for _ in range(_CAS_MAX_RETRIES):
            acct = await self._get_or_create_credit_account(db, agent.workspace_id)
            now = utc_now()
            expected_version = acct.lock_version
            available_monthly = acct.monthly_balance
            if (
                acct.monthly_expires_at is not None
                and (_as_utc(acct.monthly_expires_at) or now) <= now
            ):
                available_monthly = 0

            deduct_monthly = min(available_monthly, cost)
            remaining = cost - deduct_monthly
            deduct_pack = min(acct.pack_balance, remaining)

            new_monthly = available_monthly - deduct_monthly
            new_pack = acct.pack_balance - deduct_pack

            try:
                async with db.begin_nested():
                    update_stmt = (
                        update(CreditAccount)
                        .where(
                            CreditAccount.workspace_id == agent.workspace_id,
                            CreditAccount.lock_version == expected_version,
                        )
                        .values(
                            monthly_balance=new_monthly,
                            pack_balance=new_pack,
                            lock_version=CreditAccount.lock_version + 1,
                            updated_at=now,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    res = cast(CursorResult[Any], await db.execute(update_stmt))
                    if res.rowcount == 1:
                        db.add(
                            CreditLedger(
                                workspace_id=agent.workspace_id,
                                request_id=request_id,
                                change_type="CONSUME",
                                delta_monthly=-deduct_monthly,
                                delta_pack=-deduct_pack,
                                model_name=model_name,
                                prompt_tokens=prompt_tokens,
                                completion_tokens=completion_tokens,
                            )
                        )
                        await db.flush()
                        committed = True
                    else:
                        committed = False
            except IntegrityError:
                # Savepoint 已同时回滚本次扣点与重复账本写入，按幂等返回已扣点数
                existing = await self._find_ledger(
                    db,
                    workspace_id=agent.workspace_id,
                    request_id=request_id,
                    change_type="CONSUME",
                )
                if existing is not None:
                    return abs(existing.delta_monthly) + abs(existing.delta_pack)
                raise

            if committed:
                await db.refresh(acct)
                return deduct_monthly + deduct_pack

            existing = await self._find_ledger(
                db,
                workspace_id=agent.workspace_id,
                request_id=request_id,
                change_type="CONSUME",
            )
            if existing is not None:
                return abs(existing.delta_monthly) + abs(existing.delta_pack)
            db.expire(acct)

        raise AppError(ErrorCode.CONFLICT, "点数账户并发冲突，请重试", http_status=409)
