"""结构化商品批量同步与知识库分片写入服务（无 N+1 查询，统一事务收口）。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import CommerceProduct, KnowledgeChunk, utc_now


@dataclass(frozen=True)
class ProductSyncPayload:
    """结构化商品同步值对象。"""

    external_product_id: str
    title: str
    skus: list[dict[str, Any]] = field(default_factory=list)
    selling_points: str = ""
    policy_notes: str = ""


@dataclass(frozen=True)
class KnowledgeChunkPayload:
    """知识库分片写入值对象。"""

    content: str
    kb_id: int = 1
    doc_id: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)


async def sync_products(
    db: AsyncSession,
    *,
    workspace_id: int,
    items: Sequence[ProductSyncPayload],
) -> int:
    """按 workspace_id 批量增量同步结构化商品（批内去重保留末条 + 单次 IN 查询消除 N+1）。"""
    if not items:
        return 0

    # 批内按 external_product_id 去重，后出现的记录覆盖前者，避免同批次唯一索引冲突
    deduped: dict[str, ProductSyncPayload] = {}
    for item in items:
        deduped[item.external_product_id] = item

    ext_ids = list(deduped.keys())
    stmt = select(CommerceProduct).where(
        CommerceProduct.workspace_id == workspace_id,
        CommerceProduct.is_deleted == 0,
        CommerceProduct.external_product_id.in_(ext_ids),
    )
    existing_rows = list((await db.execute(stmt)).scalars().all())
    existing_by_ext_id = {row.external_product_id: row for row in existing_rows}

    now = utc_now()
    new_rows: list[CommerceProduct] = []
    for ext_id, item in deduped.items():
        existing = existing_by_ext_id.get(ext_id)
        if existing is None:
            new_rows.append(
                CommerceProduct(
                    workspace_id=workspace_id,
                    external_product_id=item.external_product_id,
                    title=item.title,
                    skus_json=item.skus,
                    selling_points=item.selling_points,
                    policy_notes=item.policy_notes,
                    synced_at=now,
                    created_by=0,
                    updated_by=0,
                    status=1,
                    is_deleted=0,
                )
            )
        else:
            existing.title = item.title
            existing.skus_json = item.skus
            existing.selling_points = item.selling_points
            existing.policy_notes = item.policy_notes
            existing.synced_at = now
            existing.updated_by = 0

    if new_rows:
        db.add_all(new_rows)
    await db.commit()
    return len(deduped)


async def add_knowledge_chunks(
    db: AsyncSession,
    *,
    workspace_id: int,
    items: Sequence[KnowledgeChunkPayload],
) -> int:
    """向指定工作空间批量写入知识库分片并提交事务。"""
    if not items:
        return 0

    rows = [
        KnowledgeChunk(
            workspace_id=workspace_id,
            kb_id=item.kb_id,
            doc_id=item.doc_id,
            content=item.content,
            metadata_json=item.metadata,
            created_by=0,
            updated_by=0,
            status=1,
            is_deleted=0,
        )
        for item in items
    ]
    db.add_all(rows)
    await db.commit()
    return len(rows)
