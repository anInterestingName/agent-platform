"""混合检索服务：结合结构化商品查询与知识库片段检索。"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import CommerceProduct, KnowledgeChunk


@dataclass(frozen=True)
class RetrievedContext:
    """检索返回的结构化商品与知识库证据。"""

    products: list[CommerceProduct]
    chunks: list[KnowledgeChunk]

    def format_for_prompt(self) -> str:
        """将检索命中的商品信息与知识片段格式化为模型提示词上下文。"""
        sections: list[str] = []
        if self.products:
            lines = ["【商品信息】"]
            for p in self.products:
                sku_parts: list[str] = []
                for s in (p.skus_json or [])[:5]:
                    label = s.get("name", s.get("sku_id", "规格"))
                    price = s.get("price", "-")
                    stock = s.get("stock", "-")
                    sku_parts.append(f"{label}:¥{price}/库存{stock}")
                sku_desc = ", ".join(sku_parts)
                lines.append(
                    f"- {p.title} (ID:{p.external_product_id}) | 卖点:{p.selling_points} "
                    f"| 规则:{p.policy_notes} | 规格:{sku_desc}"
                )
            sections.append("\n".join(lines))

        if self.chunks:
            lines = ["【知识库参考】"]
            for idx, c in enumerate(self.chunks, start=1):
                lines.append(f"[{idx}] {c.content}")
            sections.append("\n".join(lines))

        return "\n\n".join(sections)


def _is_postgresql(db: AsyncSession) -> bool:
    """判断异步会话底层方言是否为 PostgreSQL，兼容连接池引擎、直连与测试替身。"""
    bind = getattr(db, "bind", None)
    if bind is None:
        try:
            bind = db.get_bind()
        except Exception:
            return False
    dialect = getattr(bind, "dialect", None)
    return getattr(dialect, "name", "") == "postgresql"


class KnowledgeRetriever:
    """按 workspace_id 强隔离检索商品与知识片段（PG 优先走 GIN content_tsv，支持平滑回退）。"""

    async def retrieve(
        self,
        db: AsyncSession,
        *,
        workspace_id: int,
        query: str,
        product_ids: list[str] | None = None,
        top_k: int = 4,
    ) -> RetrievedContext:
        """按工作空间强隔离检索相关商品与知识片段，所有查询保持确定性排序。"""
        query_stripped = query.strip()
        products: list[CommerceProduct] = []
        if product_ids:
            p_stmt = (
                select(CommerceProduct)
                .where(
                    CommerceProduct.workspace_id == workspace_id,
                    CommerceProduct.is_deleted == 0,
                    CommerceProduct.status == 1,
                    CommerceProduct.external_product_id.in_(product_ids),
                )
                .order_by(CommerceProduct.created_at.desc(), CommerceProduct.id.desc())
            )
            products = list((await db.execute(p_stmt)).scalars().all())
        elif query_stripped:
            # 无商品卡片时按标题做轻量关键词召回，显式排序避免无序 limit 导致结果漂移
            all_products = (
                (
                    await db.execute(
                        select(CommerceProduct)
                        .where(
                            CommerceProduct.workspace_id == workspace_id,
                            CommerceProduct.is_deleted == 0,
                            CommerceProduct.status == 1,
                        )
                        .order_by(CommerceProduct.created_at.desc(), CommerceProduct.id.desc())
                        .limit(50)
                    )
                )
                .scalars()
                .all()
            )
            terms = _extract_terms(query_stripped)
            products = [p for p in all_products if any(tok in p.title.lower() for tok in terms)][:2]

        top_chunks: list[KnowledgeChunk] = []
        if query_stripped and top_k > 0:
            if _is_postgresql(db):
                top_chunks = await self._search_chunks_postgres(
                    db,
                    workspace_id=workspace_id,
                    query=query_stripped,
                    top_k=top_k,
                )
            if not top_chunks:
                top_chunks = await self._search_chunks_fallback(
                    db,
                    workspace_id=workspace_id,
                    query=query_stripped,
                    top_k=top_k,
                )

        return RetrievedContext(products=products, chunks=top_chunks)

    async def _search_chunks_postgres(
        self,
        db: AsyncSession,
        *,
        workspace_id: int,
        query: str,
        top_k: int,
    ) -> list[KnowledgeChunk]:
        """在 PostgreSQL 下优先命中 GIN (content_tsv) 全文索引并按 ts_rank 确定性排序。"""
        fts_stmt = text(
            """
            SELECT id
            FROM knowledge_chunks
            WHERE workspace_id = :workspace_id
              AND is_deleted = 0
              AND status = 1
              AND content_tsv @@ plainto_tsquery('simple', :q)
            ORDER BY ts_rank(content_tsv, plainto_tsquery('simple', :q)) DESC,
                     created_at DESC,
                     id DESC
            LIMIT :top_k
            """
        )
        rows = (
            (
                await db.execute(
                    fts_stmt,
                    {
                        "workspace_id": workspace_id,
                        "q": query,
                        "top_k": top_k,
                    },
                )
            )
            .scalars()
            .all()
        )
        chunk_ids = [int(cid) for cid in rows]
        if not chunk_ids:
            return []

        chunks_by_id = {
            chunk.id: chunk
            for chunk in (
                await db.execute(
                    select(KnowledgeChunk).where(
                        KnowledgeChunk.workspace_id == workspace_id,
                        KnowledgeChunk.is_deleted == 0,
                        KnowledgeChunk.status == 1,
                        KnowledgeChunk.id.in_(chunk_ids),
                    )
                )
            )
            .scalars()
            .all()
        }
        return [chunks_by_id[cid] for cid in chunk_ids if cid in chunks_by_id]

    async def _search_chunks_fallback(
        self,
        db: AsyncSession,
        *,
        workspace_id: int,
        query: str,
        top_k: int,
    ) -> list[KnowledgeChunk]:
        """在非 PostgreSQL 或全文检索无命中时，按确定性顺序回退至轻量双字词匹配。"""
        chunks_all = (
            (
                await db.execute(
                    select(KnowledgeChunk)
                    .where(
                        KnowledgeChunk.workspace_id == workspace_id,
                        KnowledgeChunk.is_deleted == 0,
                        KnowledgeChunk.status == 1,
                    )
                    .order_by(KnowledgeChunk.created_at.desc(), KnowledgeChunk.id.desc())
                    .limit(200)
                )
            )
            .scalars()
            .all()
        )

        terms = _extract_terms(query)
        scored: list[tuple[int, KnowledgeChunk]] = []
        for chunk in chunks_all:
            content_lower = chunk.content.lower()
            score = sum(1 for t in terms if t in content_lower)
            if score > 0:
                scored.append((score, chunk))
        # Timsort 为稳定排序，同分分片自然保持 (created_at DESC, id DESC) 确定性顺序
        scored.sort(key=lambda item: item[0], reverse=True)
        return [c for _, c in scored[:top_k]]


def _extract_terms(raw_text: str) -> list[str]:
    """抽取中文双字词与英文词元，避免引入额外分词重依赖。"""
    cleaned = "".join(ch if ch.isalnum() else " " for ch in raw_text.lower())
    terms: set[str] = set()
    for part in cleaned.split():
        if len(part) <= 4:
            if len(part) >= 2:
                terms.add(part)
        else:
            terms.add(part)
            for i in range(len(part) - 1):
                terms.add(part[i : i + 2])
    return sorted(terms)
