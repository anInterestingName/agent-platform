"""为 workspaces 表增加活跃记录部分唯一索引，防止并发重复初始化商家工作空间。

Revision ID: 0002_workspace_unique_index
Revises: 0001_initial_schema
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op

revision = "0002_workspace_unique_index"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_workspaces_owner;")
    op.execute(
        """
        CREATE UNIQUE INDEX uq_workspaces_owner_active
            ON workspaces (blade_tenant_id, owner_blade_user_id)
            WHERE is_deleted = 0;
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_workspaces_owner_active;")
    op.execute(
        """
        CREATE INDEX idx_workspaces_owner
            ON workspaces (blade_tenant_id, owner_blade_user_id, is_deleted);
        """
    )
