"""平台核心 ORM 数据模型（兼容 PostgreSQL JSONB/部分唯一索引与测试环境 SQLite）。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base
from core.ids import generate_id


def utc_now() -> datetime:
    """返回带 UTC 时区的当前时间。"""
    return datetime.now(UTC)


JSONType = JSON().with_variant(JSONB(), "postgresql")


class Workspace(Base):
    """商家工作空间（多租户顶层隔离边界，与 go-blade OIDC 账号关联）。"""

    __tablename__ = "workspaces"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    blade_tenant_id: Mapped[str] = mapped_column(String(12), nullable=False, default="000000")
    owner_blade_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    is_deleted: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)

    __table_args__ = (
        Index(
            "uq_workspaces_owner_active",
            "blade_tenant_id",
            "owner_blade_user_id",
            unique=True,
            postgresql_where=text("is_deleted = 0"),
            sqlite_where=text("is_deleted = 0"),
        ),
    )


class EntitlementVersion(Base):
    """可在 go-blade 商城上架绑定的不可变权益版本（全局配置表）。"""

    __tablename__ = "entitlement_versions"

    version_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    blade_tenant_id: Mapped[str] = mapped_column(String(12), nullable=False, default="000000")
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    plan_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    display_items_json: Mapped[list[dict[str, str]]] = mapped_column(
        JSONType, nullable=False, default=list
    )
    quota_spec_json: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    max_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    sales_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class FulfillmentRecord(Base):
    """商城履约永久幂等记录表，按 (blade_tenant_id, fulfillment_id) 保证精确一次交付。"""

    __tablename__ = "fulfillment_records"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    blade_tenant_id: Mapped[str] = mapped_column(String(12), nullable=False)
    fulfillment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    buyer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version_id: Mapped[str] = mapped_column(String(128), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    product_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    failure_code: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        # 与 0001_initial_schema.py 中未显式命名的 UNIQUE 对齐，避免 PG alembic check 误报约束名漂移
        UniqueConstraint("blade_tenant_id", "fulfillment_id"),
    )


class WorkspaceSubscription(Base):
    """工作空间生效中的订阅权益（区分 BYOK 订阅与托管订阅）。"""

    __tablename__ = "workspace_subscriptions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    plan_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    version_id: Mapped[str] = mapped_column(String(128), nullable=False)
    quota_spec_json: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)

    __table_args__ = (Index("idx_workspace_subs_ws", "workspace_id", "plan_kind", "status"),)


class CreditAccount(Base):
    """平台托管模式点数余额账户（优先扣减月度赠点，再扣减永久加油包，带并发版本号）。"""

    __tablename__ = "credit_accounts"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), primary_key=True
    )
    monthly_balance: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    monthly_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pack_balance: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    lock_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class CreditLedger(Base):
    """不可变点数变动幂等账本流水。"""

    __tablename__ = "credit_ledger"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    change_type: Mapped[str] = mapped_column(String(32), nullable=False)
    delta_monthly: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    delta_pack: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    model_name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    __table_args__ = (
        # 与 0001_initial_schema.py 中未显式命名的 UNIQUE 对齐，避免 PG alembic check 误报约束名漂移
        UniqueConstraint("workspace_id", "request_id", "change_type"),
    )


class ByokProviderKey(Base):
    """客户自带大模型 API Key（AES-256-GCM 密文落盘，支持逻辑删除）。"""

    __tablename__ = "byok_provider_keys"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    base_url: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    key_masked: Mapped[str] = mapped_column(String(32), nullable=False)
    key_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    is_deleted: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)


class Agent(Base):
    """工作空间下创建的 Agent 实例（显式锁定计费模式 hosted / byok，支持逻辑删除）。"""

    __tablename__ = "agents"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    template_type: Mapped[str] = mapped_column(String(64), nullable=False, default="ecommerce_cs")
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    billing_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="hosted")
    byok_key_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("byok_provider_keys.id"), nullable=True
    )
    model_name: Mapped[str] = mapped_column(String(64), nullable=False, default="deepseek-chat")
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    is_deleted: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)


class ApiKey(Base):
    """对外交付 Open API 密钥（仅保存 SHA-256 哈希，支持逻辑删除）。"""

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    allowed_agent_ids: Mapped[list[int]] = mapped_column(JSONType, nullable=False, default=list)
    allowed_origins: Mapped[list[str]] = mapped_column(JSONType, nullable=False, default=list)
    rpm_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    is_deleted: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)


class ToolDefinition(Base):
    """商家自定义的外部 HTTP Webhook 工具配置（软删除后允许同名重建）。"""

    __tablename__ = "tool_definitions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    agent_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("agents.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    endpoint_url: Mapped[str] = mapped_column(String(512), nullable=False)
    input_schema_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict
    )
    secret_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    secret_nonce: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    timeout_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=3000)
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    is_deleted: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)

    __table_args__ = (
        Index(
            "uq_tool_agent_name_active",
            "agent_id",
            "name",
            unique=True,
            postgresql_where=text("is_deleted = 0"),
            sqlite_where=text("is_deleted = 0"),
        ),
    )


class ChannelBinding(Base):
    """电商平台店铺或外部渠道绑定（软删除解绑后允许重新绑定同一店铺）。"""

    __tablename__ = "channel_bindings"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    agent_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("agents.id"), nullable=False)
    channel_type: Mapped[str] = mapped_column(String(32), nullable=False)
    external_shop_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    reply_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="copilot")
    credentials_cipher: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    credentials_nonce: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    is_deleted: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)

    __table_args__ = (
        Index(
            "uq_channel_shop_active",
            "channel_type",
            "external_shop_id",
            unique=True,
            postgresql_where=text("is_deleted = 0"),
            sqlite_where=text("is_deleted = 0"),
        ),
    )


class KnowledgeChunk(Base):
    """知识库分片表（PostgreSQL 下配合 pgvector/tsvector，支持逻辑删除）。"""

    __tablename__ = "knowledge_chunks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    kb_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    doc_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    is_deleted: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)

    __table_args__ = (
        Index(
            "idx_kb_chunks_ws_kb",
            "workspace_id",
            "kb_id",
            postgresql_where=text("is_deleted = 0"),
            sqlite_where=text("is_deleted = 0"),
        ),
    )


class CommerceProduct(Base):
    """结构化商品与规则库（软删除后允许同一外部商品 ID 重新同步）。"""

    __tablename__ = "commerce_products"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    channel_binding_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    external_product_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    skus_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, nullable=False, default=list)
    selling_points: Mapped[str] = mapped_column(Text, nullable=False, default="")
    policy_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    is_deleted: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)

    __table_args__ = (
        Index(
            "uq_ws_ext_product_active",
            "workspace_id",
            "external_product_id",
            unique=True,
            postgresql_where=text("is_deleted = 0"),
            sqlite_where=text("is_deleted = 0"),
        ),
    )


class Conversation(Base):
    """统一多渠道会话状态与情绪累计表。"""

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    agent_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("agents.id"), nullable=False)
    channel_type: Mapped[str] = mapped_column(String(32), nullable=False)
    external_conv_id: Mapped[str] = mapped_column(String(128), nullable=False)
    end_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="ai")
    emotion_state: Mapped[str] = mapped_column(String(16), nullable=False, default="neutral")
    negative_streak: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    last_message_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    __table_args__ = (
        # 与 0001_initial_schema.py 中未显式命名的 UNIQUE 对齐，避免 PG alembic check 误报约束名漂移
        UniqueConstraint("workspace_id", "channel_type", "external_conv_id"),
    )


class Message(Base):
    """不可变会话消息追加明细表。"""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("conversations.id"), nullable=False
    )
    external_msg_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    attachments_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType, nullable=False, default=list
    )
    tool_calls_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType, nullable=False, default=list
    )
    guardrail_hit: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    __table_args__ = (Index("idx_messages_conv", "conversation_id", "created_at"),)


class GuardrailEvent(Base):
    """不可变合规护栏拦截与情绪升级审计表。"""

    __tablename__ = "guardrail_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=generate_id)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("conversations.id"), nullable=False
    )
    rule_code: Mapped[str] = mapped_column(String(64), nullable=False)
    action_taken: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workspaces.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
