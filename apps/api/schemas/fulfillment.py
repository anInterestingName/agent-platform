"""内部商城履约（/internal/fulfillment/*）请求与强类型响应 Schema，严格对齐 fulfillment.proto。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class SubmitFulfillmentPayload(BaseModel):
    """提交幂等商城履约请求体。"""

    fulfillment_id: str = Field(..., min_length=1, max_length=64)
    order_id: str = Field(..., min_length=1, max_length=64)
    buyer_id: str = Field(..., min_length=1, max_length=64)
    version_id: str = Field(..., min_length=1, max_length=128)
    quantity: int = Field(..., ge=1, le=100)
    product_id: str = Field(default="", max_length=64)


class DisplayItemOut(BaseModel):
    """向买家展示的权益条目键值。"""

    label: str
    value: str


class EntitlementVersionOut(BaseModel):
    """可绑定销售的权益版本详情。"""

    version_id: str
    title: str
    plan_kind: str
    display_items: list[DisplayItemOut] = Field(default_factory=list)
    max_quantity: int


class EntitlementVersionPageOut(BaseModel):
    """权益版本分页列表响应。"""

    records: list[EntitlementVersionOut]
    total: int
    current: int
    size: int


class FulfillmentResultOut(BaseModel):
    """持久化商城履约结果响应。"""

    fulfillment_id: str
    status: str
    resource_id: str = ""
    failure_code: str = ""
