"""商家工作台 MVP 路由（薄路由层，仅做入参校验、依赖注入、调用服务与包装响应）。

通过 Ory Hydra OIDC 登录管理 Workspace、BYOK 密钥、Agent、API Key 与工具，
统一返回 go-blade / Saber 风格信封 ConsoleResponse[T] 与 IPage[T] 分页。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from apps.api.deps import ConsoleUserDep, ContainerDep, DbSession
from apps.api.schemas.console import (
    AgentOut,
    ApiKeyCreatedOut,
    ByokKeyOut,
    CreateAgentRequest,
    CreateApiKeyRequest,
    CreateByokKeyRequest,
    CreateToolRequest,
    CreditsOut,
    DeleteResultOut,
    SubscriptionOut,
    ToolOut,
    WorkspaceMeOut,
)
from core.response import ConsoleResponse, IPage, console_ok, make_page
from core.tenancy.service import ConsoleWorkspaceService

router = APIRouter(prefix="/console", tags=["console"])
_workspace_service = ConsoleWorkspaceService()


@router.get("/workspace/me", response_model=ConsoleResponse[WorkspaceMeOut])
async def get_my_workspace(
    principal: ConsoleUserDep,
    db: DbSession,
) -> ConsoleResponse[WorkspaceMeOut]:
    """查询或初始化当前商家的默认工作空间、订阅与托管点数余额。"""
    overview = await _workspace_service.get_or_init_workspace_overview(db, principal)
    return console_ok(
        WorkspaceMeOut(
            workspace_id=str(overview.workspace.id),
            name=overview.workspace.name,
            subscriptions=[
                SubscriptionOut(
                    id=str(s.id),
                    plan_kind=s.plan_kind,
                    version_id=s.version_id,
                    expires_at=s.expires_at.isoformat(),
                    status=s.status,
                )
                for s in overview.subscriptions
            ],
            credits=CreditsOut(
                monthly_balance=overview.monthly_balance,
                pack_balance=overview.pack_balance,
            ),
        )
    )


@router.post("/byok-keys", response_model=ConsoleResponse[ByokKeyOut])
async def create_byok_key(
    req: CreateByokKeyRequest,
    principal: ConsoleUserDep,
    db: DbSession,
    container: ContainerDep,
) -> ConsoleResponse[ByokKeyOut]:
    """加密保存客户自带模型 API Key，响应仅返回掩码。"""
    row = await _workspace_service.create_byok_key(
        db,
        principal,
        provider=req.provider,
        base_url=req.base_url,
        api_key=req.api_key,
        secret_box=container.secret_box,
        allow_http_outbound=container.settings.app_env in {"dev", "test"},
        allow_private_outbound=container.settings.allow_private_outbound_urls,
    )
    return console_ok(ByokKeyOut(id=str(row.id), provider=row.provider, key_masked=row.key_masked))


@router.get("/agents", response_model=ConsoleResponse[IPage[AgentOut]])
async def list_agents(
    principal: ConsoleUserDep,
    db: DbSession,
    current: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ConsoleResponse[IPage[AgentOut]]:
    """按标准 IPage 分页列出当前工作空间下未删除的 Agent（纯只读无写副作用）。"""
    rows, total = await _workspace_service.list_agents(
        db,
        principal,
        current=current,
        size=size,
    )
    records = [
        AgentOut(
            id=str(agent.id),
            name=agent.name,
            template_type=agent.template_type,
            billing_mode=agent.billing_mode,
            model_name=agent.model_name,
            status=agent.status,
        )
        for agent in rows
    ]
    return console_ok(make_page(records, total=total, current=current, size=size))


@router.post("/agents", response_model=ConsoleResponse[AgentOut])
async def create_agent(
    req: CreateAgentRequest,
    principal: ConsoleUserDep,
    db: DbSession,
    container: ContainerDep,
) -> ConsoleResponse[AgentOut]:
    """在当前工作空间创建 Agent，关联 BYOK 密钥时校验归属与软删状态。"""
    agent = await _workspace_service.create_agent(
        db,
        principal,
        template_type=req.template_type,
        name=req.name,
        billing_mode=req.billing_mode,
        byok_key_id=req.byok_key_id,
        model_name=req.model_name,
        config_json=req.config_json,
        supported_templates=container.registry.list_templates(),
    )
    return console_ok(
        AgentOut(
            id=str(agent.id),
            name=agent.name,
            template_type=agent.template_type,
            billing_mode=agent.billing_mode,
            model_name=agent.model_name,
            status=agent.status,
        )
    )


@router.delete("/agents/{agent_id}", response_model=ConsoleResponse[DeleteResultOut])
async def delete_agent(
    agent_id: int,
    principal: ConsoleUserDep,
    db: DbSession,
) -> ConsoleResponse[DeleteResultOut]:
    """逻辑删除指定 Agent（保留历史会话与账本外键完整性）。"""
    agent = await _workspace_service.delete_agent(db, principal, agent_id=agent_id)
    return console_ok(DeleteResultOut(id=str(agent.id), deleted=True))


@router.post("/api-keys", response_model=ConsoleResponse[ApiKeyCreatedOut])
async def create_api_key(
    req: CreateApiKeyRequest,
    principal: ConsoleUserDep,
    db: DbSession,
) -> ConsoleResponse[ApiKeyCreatedOut]:
    """签发 Open API Key（仅创建响应中明文返回一次）。"""
    created = await _workspace_service.create_api_key(
        db,
        principal,
        name=req.name,
        allowed_agent_ids=req.allowed_agent_ids,
        allowed_origins=req.allowed_origins,
        rpm_limit=req.rpm_limit,
    )
    row = created.api_key_row
    return console_ok(
        ApiKeyCreatedOut(
            id=str(row.id),
            name=row.name,
            api_key=created.plaintext,
            key_prefix=row.key_prefix,
        )
    )


@router.post("/agents/{agent_id}/tools", response_model=ConsoleResponse[ToolOut])
async def register_agent_tool(
    agent_id: int,
    req: CreateToolRequest,
    principal: ConsoleUserDep,
    db: DbSession,
    container: ContainerDep,
) -> ConsoleResponse[ToolOut]:
    """为指定未删除 Agent 注册外部业务 HTTP Webhook 工具。"""
    tool = await _workspace_service.register_agent_tool(
        db,
        principal,
        agent_id=agent_id,
        name=req.name,
        description=req.description,
        endpoint_url=req.endpoint_url,
        input_schema_json=req.input_schema_json,
        signing_secret=req.signing_secret,
        timeout_ms=req.timeout_ms,
        secret_box=container.secret_box,
        allow_http_outbound=container.settings.app_env in {"dev", "test"},
        allow_private_outbound=container.settings.allow_private_outbound_urls,
    )
    return console_ok(ToolOut(id=str(tool.id), name=tool.name, endpoint_url=tool.endpoint_url))
