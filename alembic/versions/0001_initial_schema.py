"""初始多 Agent 平台 PostgreSQL 16 + pgvector 表结构。

遵循字段顺序约定：id -> 核心业务字段 -> workspace_id -> 基础审计元数据，
可软删业务表的唯一约束统一采用 WHERE is_deleted = 0 部分唯一索引。

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None

# asyncpg 使用 Extended Query Protocol，单次 op.execute 仅允许执行一条 SQL 语句
_UPGRADE_STATEMENTS: tuple[str, ...] = (
    "CREATE EXTENSION IF NOT EXISTS vector;",
    """
    CREATE TABLE workspaces (
        id                  BIGINT PRIMARY KEY,
        name                VARCHAR(128) NOT NULL,
        blade_tenant_id     VARCHAR(12) NOT NULL DEFAULT '000000',
        owner_blade_user_id BIGINT NOT NULL,
        created_by          BIGINT NOT NULL DEFAULT 0,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_by          BIGINT NOT NULL DEFAULT 0,
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status              SMALLINT NOT NULL DEFAULT 1,
        is_deleted          SMALLINT NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE INDEX idx_workspaces_owner
        ON workspaces (blade_tenant_id, owner_blade_user_id, is_deleted);
    """,
    """
    CREATE TABLE entitlement_versions (
        version_id          VARCHAR(128) PRIMARY KEY,
        blade_tenant_id     VARCHAR(12) NOT NULL DEFAULT '000000',
        title               VARCHAR(200) NOT NULL,
        plan_kind           VARCHAR(32) NOT NULL,
        display_items_json  JSONB NOT NULL DEFAULT '[]'::jsonb,
        quota_spec_json     JSONB NOT NULL DEFAULT '{}'::jsonb,
        max_quantity        INT NOT NULL DEFAULT 1,
        sales_enabled       BOOLEAN NOT NULL DEFAULT TRUE,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE TABLE fulfillment_records (
        id                  BIGINT PRIMARY KEY,
        blade_tenant_id     VARCHAR(12) NOT NULL,
        fulfillment_id      VARCHAR(64) NOT NULL,
        order_id            VARCHAR(64) NOT NULL,
        buyer_id            VARCHAR(64) NOT NULL,
        version_id          VARCHAR(128) NOT NULL,
        quantity            INT NOT NULL,
        product_id          VARCHAR(64) NOT NULL DEFAULT '',
        request_digest      VARCHAR(64) NOT NULL,
        status              VARCHAR(32) NOT NULL,
        resource_id         VARCHAR(128) NOT NULL DEFAULT '',
        failure_code        VARCHAR(64) NOT NULL DEFAULT '',
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (blade_tenant_id, fulfillment_id)
    );
    """,
    """
    CREATE TABLE workspace_subscriptions (
        id                  BIGINT PRIMARY KEY,
        plan_kind           VARCHAR(32) NOT NULL,
        version_id          VARCHAR(128) NOT NULL,
        quota_spec_json     JSONB NOT NULL DEFAULT '{}'::jsonb,
        starts_at           TIMESTAMPTZ NOT NULL,
        expires_at          TIMESTAMPTZ NOT NULL,
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status              SMALLINT NOT NULL DEFAULT 1
    );
    """,
    """
    CREATE INDEX idx_workspace_subs_ws
        ON workspace_subscriptions (workspace_id, plan_kind, status);
    """,
    """
    CREATE TABLE credit_accounts (
        workspace_id        BIGINT PRIMARY KEY REFERENCES workspaces(id),
        monthly_balance     BIGINT NOT NULL DEFAULT 0,
        monthly_expires_at  TIMESTAMPTZ,
        pack_balance        BIGINT NOT NULL DEFAULT 0,
        lock_version        INT NOT NULL DEFAULT 0,
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE TABLE credit_ledger (
        id                  BIGINT PRIMARY KEY,
        request_id          VARCHAR(128) NOT NULL,
        change_type         VARCHAR(32) NOT NULL,
        delta_monthly       BIGINT NOT NULL DEFAULT 0,
        delta_pack          BIGINT NOT NULL DEFAULT 0,
        model_name          VARCHAR(64) NOT NULL DEFAULT '',
        prompt_tokens       INT NOT NULL DEFAULT 0,
        completion_tokens   INT NOT NULL DEFAULT 0,
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (workspace_id, request_id, change_type)
    );
    """,
    """
    CREATE TABLE byok_provider_keys (
        id                  BIGINT PRIMARY KEY,
        provider            VARCHAR(32) NOT NULL,
        base_url            VARCHAR(256) NOT NULL DEFAULT '',
        key_masked          VARCHAR(32) NOT NULL,
        key_ciphertext      BYTEA NOT NULL,
        key_nonce           BYTEA NOT NULL,
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_by          BIGINT NOT NULL DEFAULT 0,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_by          BIGINT NOT NULL DEFAULT 0,
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status              SMALLINT NOT NULL DEFAULT 1,
        is_deleted          SMALLINT NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE TABLE agents (
        id                  BIGINT PRIMARY KEY,
        template_type       VARCHAR(64) NOT NULL,
        name                VARCHAR(128) NOT NULL,
        billing_mode        VARCHAR(16) NOT NULL,
        byok_key_id         BIGINT REFERENCES byok_provider_keys(id),
        model_name          VARCHAR(64) NOT NULL,
        config_json         JSONB NOT NULL DEFAULT '{}'::jsonb,
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_by          BIGINT NOT NULL DEFAULT 0,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_by          BIGINT NOT NULL DEFAULT 0,
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status              SMALLINT NOT NULL DEFAULT 1,
        is_deleted          SMALLINT NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE TABLE api_keys (
        id                  BIGINT PRIMARY KEY,
        name                VARCHAR(64) NOT NULL,
        key_prefix          VARCHAR(16) NOT NULL,
        key_hash            VARCHAR(64) NOT NULL UNIQUE,
        allowed_agent_ids   JSONB NOT NULL DEFAULT '[]'::jsonb,
        allowed_origins     JSONB NOT NULL DEFAULT '[]'::jsonb,
        rpm_limit           INT NOT NULL DEFAULT 60,
        last_used_at        TIMESTAMPTZ,
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_by          BIGINT NOT NULL DEFAULT 0,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_by          BIGINT NOT NULL DEFAULT 0,
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status              SMALLINT NOT NULL DEFAULT 1,
        is_deleted          SMALLINT NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE TABLE tool_definitions (
        id                  BIGINT PRIMARY KEY,
        agent_id            BIGINT NOT NULL REFERENCES agents(id),
        name                VARCHAR(64) NOT NULL,
        description         TEXT NOT NULL DEFAULT '',
        endpoint_url        VARCHAR(512) NOT NULL,
        input_schema_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
        secret_ciphertext   BYTEA,
        secret_nonce        BYTEA,
        timeout_ms          INT NOT NULL DEFAULT 3000,
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_by          BIGINT NOT NULL DEFAULT 0,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_by          BIGINT NOT NULL DEFAULT 0,
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status              SMALLINT NOT NULL DEFAULT 1,
        is_deleted          SMALLINT NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE UNIQUE INDEX uq_tool_agent_name_active
        ON tool_definitions (agent_id, name) WHERE is_deleted = 0;
    """,
    """
    CREATE TABLE channel_bindings (
        id                  BIGINT PRIMARY KEY,
        agent_id            BIGINT NOT NULL REFERENCES agents(id),
        channel_type        VARCHAR(32) NOT NULL,
        external_shop_id    VARCHAR(128) NOT NULL DEFAULT '',
        reply_mode          VARCHAR(16) NOT NULL DEFAULT 'copilot',
        credentials_cipher  BYTEA,
        credentials_nonce   BYTEA,
        token_expires_at    TIMESTAMPTZ,
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_by          BIGINT NOT NULL DEFAULT 0,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_by          BIGINT NOT NULL DEFAULT 0,
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status              SMALLINT NOT NULL DEFAULT 1,
        is_deleted          SMALLINT NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE UNIQUE INDEX uq_channel_shop_active
        ON channel_bindings (channel_type, external_shop_id) WHERE is_deleted = 0;
    """,
    """
    CREATE TABLE knowledge_chunks (
        id                  BIGINT PRIMARY KEY,
        kb_id               BIGINT NOT NULL,
        doc_id              BIGINT NOT NULL,
        content             TEXT NOT NULL,
        metadata_json       JSONB NOT NULL DEFAULT '{}'::jsonb,
        content_tsv         TSVECTOR GENERATED ALWAYS AS (
            to_tsvector('simple', content)
        ) STORED,
        embedding           VECTOR(1536),
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_by          BIGINT NOT NULL DEFAULT 0,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_by          BIGINT NOT NULL DEFAULT 0,
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status              SMALLINT NOT NULL DEFAULT 1,
        is_deleted          SMALLINT NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE INDEX idx_kb_chunks_ws_kb
        ON knowledge_chunks (workspace_id, kb_id) WHERE is_deleted = 0;
    """,
    "CREATE INDEX idx_kb_chunks_tsv ON knowledge_chunks USING GIN (content_tsv);",
    """
    CREATE TABLE commerce_products (
        id                  BIGINT PRIMARY KEY,
        channel_binding_id  BIGINT,
        external_product_id VARCHAR(128) NOT NULL,
        title               VARCHAR(256) NOT NULL,
        skus_json           JSONB NOT NULL DEFAULT '[]'::jsonb,
        selling_points      TEXT NOT NULL DEFAULT '',
        policy_notes        TEXT NOT NULL DEFAULT '',
        synced_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_by          BIGINT NOT NULL DEFAULT 0,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_by          BIGINT NOT NULL DEFAULT 0,
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status              SMALLINT NOT NULL DEFAULT 1,
        is_deleted          SMALLINT NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE UNIQUE INDEX uq_ws_ext_product_active
        ON commerce_products (workspace_id, external_product_id) WHERE is_deleted = 0;
    """,
    """
    CREATE TABLE conversations (
        id                  BIGINT PRIMARY KEY,
        agent_id            BIGINT NOT NULL REFERENCES agents(id),
        channel_type        VARCHAR(32) NOT NULL,
        external_conv_id    VARCHAR(128) NOT NULL,
        end_user_id         VARCHAR(128) NOT NULL,
        mode                VARCHAR(16) NOT NULL DEFAULT 'ai',
        emotion_state       VARCHAR(16) NOT NULL DEFAULT 'neutral',
        negative_streak     SMALLINT NOT NULL DEFAULT 0,
        last_message_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (workspace_id, channel_type, external_conv_id)
    );
    """,
    """
    CREATE TABLE messages (
        id                  BIGINT PRIMARY KEY,
        conversation_id     BIGINT NOT NULL REFERENCES conversations(id),
        external_msg_id     VARCHAR(128) NOT NULL DEFAULT '',
        role                VARCHAR(16) NOT NULL,
        content_text        TEXT NOT NULL DEFAULT '',
        attachments_json    JSONB NOT NULL DEFAULT '[]'::jsonb,
        tool_calls_json     JSONB NOT NULL DEFAULT '[]'::jsonb,
        guardrail_hit       VARCHAR(64) NOT NULL DEFAULT '',
        trace_id            VARCHAR(64) NOT NULL DEFAULT '',
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    "CREATE INDEX idx_messages_conv ON messages (conversation_id, created_at);",
    """
    CREATE TABLE guardrail_events (
        id                  BIGINT PRIMARY KEY,
        conversation_id     BIGINT NOT NULL REFERENCES conversations(id),
        rule_code           VARCHAR(64) NOT NULL,
        action_taken        VARCHAR(32) NOT NULL,
        detail              TEXT NOT NULL DEFAULT '',
        workspace_id        BIGINT NOT NULL REFERENCES workspaces(id),
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
)

_DOWNGRADE_STATEMENTS: tuple[str, ...] = (
    "DROP TABLE IF EXISTS guardrail_events;",
    "DROP TABLE IF EXISTS messages;",
    "DROP TABLE IF EXISTS conversations;",
    "DROP TABLE IF EXISTS commerce_products;",
    "DROP TABLE IF EXISTS knowledge_chunks;",
    "DROP TABLE IF EXISTS channel_bindings;",
    "DROP TABLE IF EXISTS tool_definitions;",
    "DROP TABLE IF EXISTS api_keys;",
    "DROP TABLE IF EXISTS agents;",
    "DROP TABLE IF EXISTS byok_provider_keys;",
    "DROP TABLE IF EXISTS credit_ledger;",
    "DROP TABLE IF EXISTS credit_accounts;",
    "DROP TABLE IF EXISTS workspace_subscriptions;",
    "DROP TABLE IF EXISTS fulfillment_records;",
    "DROP TABLE IF EXISTS entitlement_versions;",
    "DROP TABLE IF EXISTS workspaces;",
)


def upgrade() -> None:
    for stmt in _UPGRADE_STATEMENTS:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in _DOWNGRADE_STATEMENTS:
        op.execute(stmt)
