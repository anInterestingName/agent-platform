"""内部履约执行路由：仅接收 go-blade Go Fulfillment Bridge 经 HMAC 签名转发的请求。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request

from apps.api.deps import ContainerDep, DbSession
from apps.api.schemas.fulfillment import (
    DisplayItemOut,
    EntitlementVersionOut,
    EntitlementVersionPageOut,
    FulfillmentResultOut,
    SubmitFulfillmentPayload,
)
from core.billing.service import FulfillmentSubmitInput
from core.errors import AppError, ErrorCode
from core.security.crypto import verify_hmac_sha256

router = APIRouter(
    prefix="/internal/fulfillment",
    tags=["internal-fulfillment"],
    include_in_schema=False,
)


async def _verify_bridge_signature(
    request: Request,
    container: ContainerDep,
    x_blade_tenant_id: Annotated[str | None, Header()] = None,
    x_timestamp: Annotated[str | None, Header()] = None,
    x_signature: Annotated[str | None, Header()] = None,
) -> str:
    """校验 Go Fulfillment Bridge 的租户头与防重放 HMAC-SHA256 签名。"""
    if not x_blade_tenant_id:
        raise AppError(ErrorCode.SIGNATURE_INVALID, "缺少 X-Blade-Tenant-Id", http_status=401)
    body = await request.body()
    ok = verify_hmac_sha256(
        container.settings.fulfillment_bridge_secret.get_secret_value(),
        x_timestamp or "",
        x_signature or "",
        body,
        extra=x_blade_tenant_id,
        tolerance_seconds=container.settings.fulfillment_timestamp_tolerance_seconds,
    )
    if not ok:
        raise AppError(
            ErrorCode.SIGNATURE_INVALID, "Fulfillment Bridge 签名校验失败", http_status=401
        )
    return x_blade_tenant_id


BridgeTenantDep = Annotated[str, Depends(_verify_bridge_signature)]


def _to_display_items(raw_items: list[dict[str, str]] | None) -> list[DisplayItemOut]:
    return [
        DisplayItemOut(label=str(item.get("label", "")), value=str(item.get("value", "")))
        for item in (raw_items or [])
    ]


@router.get("/versions", response_model=EntitlementVersionPageOut)
async def list_versions(
    tenant_id: BridgeTenantDep,
    db: DbSession,
    container: ContainerDep,
    current: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> EntitlementVersionPageOut:
    """列出当前租户可绑定销售的权益版本（对应 ListEntitlementVersions）。"""
    records, total = await container.billing.list_entitlement_versions(
        db, blade_tenant_id=tenant_id, current=current, size=size
    )
    return EntitlementVersionPageOut(
        records=[
            EntitlementVersionOut(
                version_id=v.version_id,
                title=v.title,
                plan_kind=v.plan_kind,
                display_items=_to_display_items(v.display_items_json),
                max_quantity=v.max_quantity,
            )
            for v in records
        ],
        total=total,
        current=current,
        size=size,
    )


@router.get("/versions/{version_id}", response_model=EntitlementVersionOut)
async def get_version(
    version_id: str,
    tenant_id: BridgeTenantDep,
    db: DbSession,
    container: ContainerDep,
    purpose: Annotated[str, Query()] = "sales_eligibility",
) -> EntitlementVersionOut:
    """核验单个权益版本的归属与销售资格（对应 GetEntitlementVersion）。"""
    v = await container.billing.get_entitlement_version(
        db, blade_tenant_id=tenant_id, version_id=version_id
    )
    if v is None:
        raise AppError(ErrorCode.VERSION_NOT_FOUND, http_status=404)
    if purpose == "sales_eligibility" and not v.sales_enabled:
        raise AppError(ErrorCode.VERSION_DISABLED, http_status=412)
    return EntitlementVersionOut(
        version_id=v.version_id,
        title=v.title,
        plan_kind=v.plan_kind,
        display_items=_to_display_items(v.display_items_json),
        max_quantity=v.max_quantity,
    )


@router.post("/submit", response_model=FulfillmentResultOut)
async def submit_fulfillment(
    payload: SubmitFulfillmentPayload,
    tenant_id: BridgeTenantDep,
    db: DbSession,
    container: ContainerDep,
) -> FulfillmentResultOut:
    """幂等执行商城履约开通（同参回放、异参 409 Conflict）。"""
    rec = await container.billing.submit_fulfillment(
        db,
        FulfillmentSubmitInput(
            blade_tenant_id=tenant_id,
            fulfillment_id=payload.fulfillment_id,
            order_id=payload.order_id,
            buyer_id=payload.buyer_id,
            version_id=payload.version_id,
            quantity=payload.quantity,
            product_id=payload.product_id,
        ),
    )
    return FulfillmentResultOut(
        fulfillment_id=rec.fulfillment_id,
        status=rec.status,
        resource_id=rec.resource_id,
        failure_code=rec.failure_code,
    )


@router.get("/{fulfillment_id}", response_model=FulfillmentResultOut)
async def get_fulfillment(
    fulfillment_id: str,
    buyer_id: Annotated[str, Query(min_length=1)],
    tenant_id: BridgeTenantDep,
    db: DbSession,
    container: ContainerDep,
) -> FulfillmentResultOut:
    """按 (tenant_id, fulfillment_id, buyer_id) 回查持久化履约结果。"""
    rec = await container.billing.get_fulfillment(
        db,
        blade_tenant_id=tenant_id,
        fulfillment_id=fulfillment_id,
        buyer_id=buyer_id,
    )
    if rec is None:
        raise AppError(ErrorCode.FULFILLMENT_NOT_FOUND, http_status=404)
    return FulfillmentResultOut(
        fulfillment_id=rec.fulfillment_id,
        status=rec.status,
        resource_id=rec.resource_id,
        failure_code=rec.failure_code,
    )
