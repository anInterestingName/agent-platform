"""商家工作空间、BYOK 密钥、Agent、API Key 与工具管理服务层。"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import (
    Agent,
    ApiKey,
    ByokProviderKey,
    CreditAccount,
    ToolDefinition,
    Workspace,
    WorkspaceSubscription,
)
from core.errors import AppError, ErrorCode
from core.security.crypto import SecretBox, mask_secret
from core.security.url_guard import validate_outbound_url
from core.tenancy.auth import (
    ApiKeyPrincipal,
    ConsolePrincipal,
    generate_api_key,
    get_or_create_owner_workspace,
    normalize_origin,
)


@dataclass(frozen=True)
class WorkspaceOverview:
    """商家工作空间概览聚合值对象。"""

    workspace: Workspace
    subscriptions: list[WorkspaceSubscription]
    monthly_balance: int
    pack_balance: int


@dataclass(frozen=True)
class CreatedApiKeyResult:
    """新签发 API Key 的持久化记录与一次性明文凭证。"""

    api_key_row: ApiKey
    plaintext: str


async def _find_active_workspace(
    db: AsyncSession,
    *,
    blade_tenant_id: str,
    blade_user_id: int,
) -> Workspace | None:
    """纯只读查找当前商家未删除的工作空间，不产生任何写入副作用。"""
    stmt = select(Workspace).where(
        Workspace.blade_tenant_id == blade_tenant_id,
        Workspace.owner_blade_user_id == blade_user_id,
        Workspace.is_deleted == 0,
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def load_active_agent(
    db: AsyncSession,
    *,
    workspace_id: int,
    agent_id: int,
) -> Agent:
    """按 workspace_id 强隔离加载启用且未软删的 Agent，不存在则抛出 404。"""
    stmt = select(Agent).where(
        Agent.id == agent_id,
        Agent.workspace_id == workspace_id,
        Agent.status == 1,
        Agent.is_deleted == 0,
    )
    agent = (await db.execute(stmt)).scalar_one_or_none()
    if agent is None:
        raise AppError(ErrorCode.AGENT_NOT_FOUND, http_status=404)
    return agent


async def load_authorized_agent(
    db: AsyncSession,
    principal: ApiKeyPrincipal,
    *,
    agent_id: int,
) -> Agent:
    """校验 Open API Key 的 Agent 授权范围并加载同工作空间下有效 Agent。"""
    if principal.allowed_agent_ids and agent_id not in principal.allowed_agent_ids:
        raise AppError(ErrorCode.AGENT_SCOPE_DENIED, http_status=403)
    return await load_active_agent(db, workspace_id=principal.workspace_id, agent_id=agent_id)


class ConsoleWorkspaceService:
    """商家工作台资源管理与多租户持久化服务。"""

    async def get_or_init_workspace_overview(
        self,
        db: AsyncSession,
        principal: ConsolePrincipal,
    ) -> WorkspaceOverview:
        """查询或初始化当前商家的默认工作空间、订阅与托管点数余额并收口事务。"""
        ws = await get_or_create_owner_workspace(
            db,
            blade_tenant_id=principal.blade_tenant_id,
            blade_user_id=principal.blade_user_id,
            actor_user_id=principal.blade_user_id,
        )
        subs = list(
            (
                await db.execute(
                    select(WorkspaceSubscription)
                    .where(WorkspaceSubscription.workspace_id == ws.id)
                    .order_by(
                        WorkspaceSubscription.created_at.desc(),
                        WorkspaceSubscription.id.desc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        acct = await db.get(CreditAccount, ws.id)
        await db.commit()
        return WorkspaceOverview(
            workspace=ws,
            subscriptions=subs,
            monthly_balance=acct.monthly_balance if acct else 0,
            pack_balance=acct.pack_balance if acct else 0,
        )

    async def create_byok_key(
        self,
        db: AsyncSession,
        principal: ConsolePrincipal,
        *,
        provider: str,
        base_url: str,
        api_key: str,
        secret_box: SecretBox,
        allow_http_outbound: bool,
        allow_private_outbound: bool,
    ) -> ByokProviderKey:
        """校验出站地址并加密保存客户自带模型 API Key。"""
        normalized_base_url = ""
        if base_url.strip():
            normalized_base_url = validate_outbound_url(
                base_url,
                allow_http=allow_http_outbound,
                allow_private=allow_private_outbound,
            )
        ws = await get_or_create_owner_workspace(
            db,
            blade_tenant_id=principal.blade_tenant_id,
            blade_user_id=principal.blade_user_id,
            actor_user_id=principal.blade_user_id,
        )
        aad = f"ws:{ws.id}:byok:{provider}".encode()
        ciphertext, nonce = secret_box.encrypt(api_key, aad=aad)
        row = ByokProviderKey(
            workspace_id=ws.id,
            provider=provider,
            base_url=normalized_base_url,
            key_masked=mask_secret(api_key),
            key_ciphertext=ciphertext,
            key_nonce=nonce,
            created_by=principal.blade_user_id,
            updated_by=principal.blade_user_id,
            status=1,
            is_deleted=0,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row

    async def list_agents(
        self,
        db: AsyncSession,
        principal: ConsolePrincipal,
        *,
        current: int = 1,
        size: int = 20,
    ) -> tuple[list[Agent], int]:
        """纯只读分页查询当前工作空间未删除 Agent；无工作空间时直接返回空集合且不写库。"""
        ws = await _find_active_workspace(
            db,
            blade_tenant_id=principal.blade_tenant_id,
            blade_user_id=principal.blade_user_id,
        )
        if ws is None:
            return [], 0

        where_cond = (Agent.workspace_id == ws.id, Agent.is_deleted == 0)
        total = (
            await db.execute(select(func.count()).select_from(Agent).where(*where_cond))
        ).scalar_one()
        rows = list(
            (
                await db.execute(
                    select(Agent)
                    .where(*where_cond)
                    .order_by(Agent.created_at.desc(), Agent.id.desc())
                    .offset((current - 1) * size)
                    .limit(size)
                )
            )
            .scalars()
            .all()
        )
        return rows, int(total)

    async def create_agent(
        self,
        db: AsyncSession,
        principal: ConsolePrincipal,
        *,
        template_type: str,
        name: str,
        billing_mode: str,
        byok_key_id: int | None,
        model_name: str,
        config_json: dict[str, Any],
        supported_templates: Collection[str],
    ) -> Agent:
        """在当前工作空间创建 Agent，BYOK 模式下严格校验密钥归属与软删状态。"""
        if template_type not in supported_templates:
            raise AppError(
                ErrorCode.TEMPLATE_UNSUPPORTED,
                f"不支持的模板类型: {template_type}",
                http_status=400,
            )
        ws = await get_or_create_owner_workspace(
            db,
            blade_tenant_id=principal.blade_tenant_id,
            blade_user_id=principal.blade_user_id,
            actor_user_id=principal.blade_user_id,
        )
        if billing_mode == "byok":
            if byok_key_id is None:
                raise AppError(ErrorCode.BYOK_KEY_MISSING, http_status=400)
            key_row = await db.get(ByokProviderKey, byok_key_id)
            if key_row is None or key_row.workspace_id != ws.id or key_row.is_deleted != 0:
                raise AppError(ErrorCode.BYOK_KEY_INVALID, http_status=404)

        agent = Agent(
            workspace_id=ws.id,
            template_type=template_type,
            name=name,
            billing_mode=billing_mode,
            byok_key_id=byok_key_id,
            model_name=model_name,
            config_json=config_json,
            created_by=principal.blade_user_id,
            updated_by=principal.blade_user_id,
            status=1,
            is_deleted=0,
        )
        db.add(agent)
        await db.commit()
        await db.refresh(agent)
        return agent

    async def delete_agent(
        self,
        db: AsyncSession,
        principal: ConsolePrincipal,
        *,
        agent_id: int,
    ) -> Agent:
        """逻辑删除当前工作空间下的指定 Agent（保留历史会话与账本外键完整性）。"""
        ws = await _find_active_workspace(
            db,
            blade_tenant_id=principal.blade_tenant_id,
            blade_user_id=principal.blade_user_id,
        )
        if ws is None:
            raise AppError(ErrorCode.AGENT_NOT_FOUND, http_status=404)
        agent = await db.get(Agent, agent_id)
        if agent is None or agent.workspace_id != ws.id or agent.is_deleted != 0:
            raise AppError(ErrorCode.AGENT_NOT_FOUND, http_status=404)
        agent.is_deleted = 1
        agent.updated_by = principal.blade_user_id
        await db.commit()
        return agent

    async def create_api_key(
        self,
        db: AsyncSession,
        principal: ConsolePrincipal,
        *,
        name: str,
        allowed_agent_ids: list[int],
        allowed_origins: list[str],
        rpm_limit: int,
    ) -> CreatedApiKeyResult:
        """规范化 Origin 白名单并签发新的 Open API Key（仅持久化 SHA-256 哈希）。"""
        normalized_origins: list[str] = []
        for raw_origin in allowed_origins:
            try:
                normalized = normalize_origin(raw_origin)
            except ValueError as exc:
                raise AppError(ErrorCode.INVALID_ARGUMENT, str(exc), http_status=400) from exc
            if normalized not in normalized_origins:
                normalized_origins.append(normalized)

        ws = await get_or_create_owner_workspace(
            db,
            blade_tenant_id=principal.blade_tenant_id,
            blade_user_id=principal.blade_user_id,
            actor_user_id=principal.blade_user_id,
        )
        plaintext, prefix, key_hash = generate_api_key()
        row = ApiKey(
            workspace_id=ws.id,
            name=name,
            key_prefix=prefix,
            key_hash=key_hash,
            allowed_agent_ids=allowed_agent_ids,
            allowed_origins=normalized_origins,
            rpm_limit=rpm_limit,
            created_by=principal.blade_user_id,
            updated_by=principal.blade_user_id,
            status=1,
            is_deleted=0,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return CreatedApiKeyResult(api_key_row=row, plaintext=plaintext)

    async def register_agent_tool(
        self,
        db: AsyncSession,
        principal: ConsolePrincipal,
        *,
        agent_id: int,
        name: str,
        description: str,
        endpoint_url: str,
        input_schema_json: dict[str, Any],
        signing_secret: str,
        timeout_ms: int,
        secret_box: SecretBox,
        allow_http_outbound: bool,
        allow_private_outbound: bool,
    ) -> ToolDefinition:
        """校验出站安全与 Agent 归属后注册外部 HTTP Webhook 工具。"""
        normalized_endpoint_url = validate_outbound_url(
            endpoint_url,
            allow_http=allow_http_outbound,
            allow_private=allow_private_outbound,
        )
        ws = await _find_active_workspace(
            db,
            blade_tenant_id=principal.blade_tenant_id,
            blade_user_id=principal.blade_user_id,
        )
        if ws is None:
            raise AppError(ErrorCode.AGENT_NOT_FOUND, http_status=404)
        agent = await db.get(Agent, agent_id)
        if agent is None or agent.workspace_id != ws.id or agent.is_deleted != 0:
            raise AppError(ErrorCode.AGENT_NOT_FOUND, http_status=404)

        ciphertext: bytes | None = None
        nonce: bytes | None = None
        if signing_secret:
            aad = f"ws:{ws.id}:tool:{name}".encode()
            ciphertext, nonce = secret_box.encrypt(signing_secret, aad=aad)

        tool = ToolDefinition(
            workspace_id=ws.id,
            agent_id=agent.id,
            name=name,
            description=description,
            endpoint_url=normalized_endpoint_url,
            input_schema_json=input_schema_json,
            secret_ciphertext=ciphertext,
            secret_nonce=nonce,
            timeout_ms=timeout_ms,
            created_by=principal.blade_user_id,
            updated_by=principal.blade_user_id,
            status=1,
            is_deleted=0,
        )
        db.add(tool)
        await db.commit()
        await db.refresh(tool)
        return tool
