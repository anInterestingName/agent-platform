"""工单 06 测试：OpenAPI 安全方案/隔离/生产文档开关、强类型 Schema、只读 GET 与批量同步去 N+1。"""

from __future__ import annotations

import base64
import json
import time
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import event, select

from apps.api.deps import InMemoryQueueAdapter
from apps.api.main import create_app
from core.config import Settings
from core.db.base import DatabaseManager
from core.db.models import CommerceProduct, Workspace
from core.security.crypto import sign_hmac_sha256

_VALID_PROD_MASTER_KEY = base64.urlsafe_b64encode(bytes(range(1, 33))).decode("ascii")


def _prod_settings(*, enable_docs_in_prod: bool = False) -> Settings:
    return Settings(
        app_env="prod",
        app_debug=False,
        oidc_dev_bypass=False,
        allow_private_outbound_urls=False,
        enable_docs_in_prod=enable_docs_in_prod,
        database_url="sqlite+aiosqlite:///:memory:",
        master_encryption_key=SecretStr(_VALID_PROD_MASTER_KEY),
        fulfillment_bridge_secret=SecretStr("prod-bridge-secret-value-strong-123456"),
        douyin_webhook_secret=SecretStr("prod-douyin-secret-value-strong-123456"),
        oidc_issuer="https://hydra.example.com/",
        oidc_jwks_url="https://hydra.example.com/.well-known/jwks.json",
    )


def _assert_no_anonymous_additional_properties(
    schema_node: Any,
    components_schemas: dict[str, Any],
    *,
    path_trace: str,
    visited_refs: set[str],
) -> None:
    """递归校验从响应入口可达的 Schema 不含裸匿名 additionalProperties 对象。"""
    if isinstance(schema_node, list):
        for idx, item in enumerate(schema_node):
            _assert_no_anonymous_additional_properties(
                item,
                components_schemas,
                path_trace=f"{path_trace}[{idx}]",
                visited_refs=visited_refs,
            )
        return

    if not isinstance(schema_node, dict):
        return

    if "$ref" in schema_node:
        ref = str(schema_node["$ref"])
        assert ref.startswith("#/components/schemas/"), f"{path_trace} 引用格式非法: {ref}"
        ref_name = ref.removeprefix("#/components/schemas/")
        assert ref_name in components_schemas, f"{path_trace} 引用未声明模型: {ref_name}"
        if ref_name not in visited_refs:
            visited_refs.add(ref_name)
            _assert_no_anonymous_additional_properties(
                components_schemas[ref_name],
                components_schemas,
                path_trace=f"{path_trace}->{ref_name}",
                visited_refs=visited_refs,
            )
        return

    assert "additionalProperties" not in schema_node, (
        f"{path_trace} 存在裸匿名 additionalProperties 字典: {schema_node}"
    )

    for key in ("properties", "items", "anyOf", "oneOf", "allOf"):
        if key not in schema_node:
            continue
        sub = schema_node[key]
        if key == "properties" and isinstance(sub, dict):
            for prop_name, prop_schema in sub.items():
                _assert_no_anonymous_additional_properties(
                    prop_schema,
                    components_schemas,
                    path_trace=f"{path_trace}.{prop_name}",
                    visited_refs=visited_refs,
                )
        else:
            _assert_no_anonymous_additional_properties(
                sub,
                components_schemas,
                path_trace=f"{path_trace}.{key}",
                visited_refs=visited_refs,
            )


@pytest.mark.asyncio
async def test_openapi_security_schemes_named_refs_and_internal_route_isolation(
    client: httpx.AsyncClient,
) -> None:
    resp = await client.get("/openapi.json")
    assert resp.status_code == 200
    spec = resp.json()

    # 1. 验证安全方案已正确注册
    security_schemes = spec.get("components", {}).get("securitySchemes", {})
    assert "ConsoleOIDCBearer" in security_schemes
    assert "OpenApiKeyBearer" in security_schemes
    assert security_schemes["ConsoleOIDCBearer"]["type"] == "http"
    assert security_schemes["ConsoleOIDCBearer"]["scheme"] == "bearer"
    assert security_schemes["OpenApiKeyBearer"]["type"] == "http"
    assert security_schemes["OpenApiKeyBearer"]["scheme"] == "bearer"

    paths: dict[str, Any] = spec.get("paths", {})
    components_schemas: dict[str, Any] = spec.get("components", {}).get("schemas", {})

    # 2. 内网履约路由与平台回调路由严禁暴露在公开 OpenAPI 文档中
    for path_key in paths:
        assert not path_key.startswith("/internal/fulfillment"), f"内网履约路由泄露: {path_key}"
        assert not path_key.startswith("/webhooks"), f"平台回调路由泄露: {path_key}"

    # 3. 校验全部 /console/* 与 /v1/* 响应均指向具名 $ref，且无裸 additionalProperties
    console_ops = 0
    v1_ops = 0
    for path_key, path_item in paths.items():
        if not (path_key.startswith("/console") or path_key.startswith("/v1")):
            continue
        for method, operation in path_item.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            security_reqs = operation.get("security", [])
            if path_key.startswith("/console"):
                console_ops += 1
                assert any("ConsoleOIDCBearer" in item for item in security_reqs), (
                    f"{method.upper()} {path_key} 缺少 ConsoleOIDCBearer 安全声明"
                )
            else:
                v1_ops += 1
                assert any("OpenApiKeyBearer" in item for item in security_reqs), (
                    f"{method.upper()} {path_key} 缺少 OpenApiKeyBearer 安全声明"
                )

            ok_resp = operation["responses"]["200"]
            json_schema = ok_resp["content"]["application/json"]["schema"]
            assert "$ref" in json_schema, (
                f"{method.upper()} {path_key} 200 响应未指向具名 $ref 模型: {json_schema}"
            )
            _assert_no_anonymous_additional_properties(
                json_schema,
                components_schemas,
                path_trace=f"{method.upper()} {path_key} 200",
                visited_refs=set(),
            )

    assert console_ops >= 7
    assert v1_ops >= 3

    # 4. 校验 /v1/agents/{agent_id}/chat 补充了 SSE 与错误码响应模型
    chat_op = paths["/v1/agents/{agent_id}/chat"]["post"]
    assert "text/event-stream" in chat_op["responses"]["200"]["content"]
    assert (
        chat_op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        == "#/components/schemas/ChatResponse"
    )
    for err_code in ("401", "402", "403", "404", "429"):
        err_schema = chat_op["responses"][err_code]["content"]["application/json"]["schema"]
        assert err_schema["$ref"] == "#/components/schemas/OpenApiErrorResponse"

    # 5. 校验探针接口也绑定了强类型响应模型
    assert (
        paths["/healthz/live"]["get"]["responses"]["200"]["content"]["application/json"]["schema"][
            "$ref"
        ]
        == "#/components/schemas/LivenessOut"
    )
    assert (
        paths["/healthz/ready"]["get"]["responses"]["200"]["content"]["application/json"]["schema"][
            "$ref"
        ]
        == "#/components/schemas/ReadinessOut"
    )


@pytest.mark.asyncio
async def test_prod_docs_disabled_by_default_and_toggleable(
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    app_closed = create_app(
        settings=_prod_settings(enable_docs_in_prod=False),
        db_manager=db_manager,
        queue=memory_queue,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_closed),
            base_url="http://testserver",
        ) as ac:
            for url in ("/docs", "/redoc", "/openapi.json"):
                resp = await ac.get(url)
                assert resp.status_code == 404, (
                    f"prod 默认应关闭 {url}，实际返回 {resp.status_code}"
                )
    finally:
        await app_closed.state.runtime_bundle.http_client.aclose()

    app_opened = create_app(
        settings=_prod_settings(enable_docs_in_prod=True),
        db_manager=db_manager,
        queue=memory_queue,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_opened),
            base_url="http://testserver",
        ) as ac:
            resp = await ac.get("/openapi.json")
            assert resp.status_code == 200
    finally:
        await app_opened.state.runtime_bundle.http_client.aclose()


@pytest.mark.asyncio
async def test_get_console_agents_is_pure_read_only_for_new_user(
    client: httpx.AsyncClient,
    db_manager: DatabaseManager,
) -> None:
    executed_sql: list[str] = []

    def _on_before_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        executed_sql.append(statement.strip())

    sync_engine = db_manager.engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", _on_before_execute)
    try:
        resp = await client.get("/console/agents", headers={"X-Dev-User-Id": "998811"})
    finally:
        event.remove(sync_engine, "before_cursor_execute", _on_before_execute)

    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 200
    assert body["success"] is True
    assert body["data"] == {
        "records": [],
        "total": 0,
        "size": 20,
        "current": 1,
        "pages": 0,
    }

    # 断言纯只读：未产生任何 INSERT / UPDATE / DELETE 语句，且数据库中无新建 Workspace
    write_stmts = [
        sql for sql in executed_sql if sql.upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert write_stmts == [], f"GET /console/agents 不应产生写副作用: {write_stmts}"

    async with db_manager.session_factory() as db:
        ws = (
            await db.execute(select(Workspace).where(Workspace.owner_blade_user_id == 998811))
        ).scalar_one_or_none()
        assert ws is None


@pytest.mark.asyncio
async def test_sync_products_batch_50_eliminates_n_plus_1_and_deduplicates(
    client: httpx.AsyncClient,
    db_manager: DatabaseManager,
) -> None:
    # 准备两个租户工作空间，验证隔离性与 N+1 消除
    ws_owner_h = {"X-Dev-User-Id": "9601"}
    ws_other_h = {"X-Dev-User-Id": "9602"}

    owner_ws_id = int(
        (await client.get("/console/workspace/me", headers=ws_owner_h)).json()["data"][
            "workspace_id"
        ]
    )
    other_ws_id = int(
        (await client.get("/console/workspace/me", headers=ws_other_h)).json()["data"][
            "workspace_id"
        ]
    )

    api_key = (
        await client.post("/console/api-keys", headers=ws_owner_h, json={"name": "sync-batch-key"})
    ).json()["data"]["api_key"]
    auth_h = {"Authorization": f"Bearer {api_key}"}

    # 预置：当前工作空间 15 条存量商品 + 1 条已软删商品 + 其他工作空间同 external_product_id 商品
    async with db_manager.session_factory() as db:
        db.add_all(
            [
                CommerceProduct(
                    workspace_id=owner_ws_id,
                    external_product_id=f"sku_{i:02d}",
                    title=f"旧标题_{i:02d}",
                    skus_json=[{"name": "旧规格", "price": 10}],
                    selling_points="旧卖点",
                    policy_notes="旧政策",
                    is_deleted=0,
                )
                for i in range(15)
            ]
            + [
                CommerceProduct(
                    workspace_id=owner_ws_id,
                    external_product_id="sku_44",
                    title="已软删旧商品",
                    is_deleted=1,
                ),
                CommerceProduct(
                    workspace_id=other_ws_id,
                    external_product_id="sku_00",
                    title="友商独立商品不可被串写",
                    is_deleted=0,
                ),
            ]
        )
        await db.commit()

    # 构造 50 条批量载荷：15 条更新 + 30 条新增（含复活 sku_44）+ 5 条批内重复项（末条生效）
    batch_items: list[dict[str, Any]] = [
        {
            "external_product_id": f"sku_{i:02d}",
            "title": f"新标题_{i:02d}",
            "skus": [{"name": "标准版", "price": 20 + i}],
            "selling_points": f"卖点_{i:02d}",
            "policy_notes": f"规则_{i:02d}",
        }
        for i in range(45)
    ]
    batch_items.extend(
        [
            {"external_product_id": "sku_00", "title": "批内末条覆盖_00"},
            {"external_product_id": "sku_05", "title": "批内末条覆盖_05"},
            {"external_product_id": "sku_14", "title": "批内末条覆盖_14"},
            {"external_product_id": "sku_20", "title": "批内末条覆盖_20"},
            {"external_product_id": "sku_44", "title": "批内末条覆盖_44"},
        ]
    )
    assert len(batch_items) == 50

    product_select_sql: list[str] = []

    def _count_product_selects(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        normalized = " ".join(statement.lower().split())
        if normalized.startswith("select") and "commerce_products" in normalized:
            product_select_sql.append(statement)

    sync_engine = db_manager.engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", _count_product_selects)
    try:
        resp = await client.post("/v1/products/sync", headers=auth_h, json=batch_items)
    finally:
        event.remove(sync_engine, "before_cursor_execute", _count_product_selects)

    assert resp.status_code == 200
    assert resp.json() == {"synced": 45}
    # 关键断言：50 条批量同步对 commerce_products 仅发起 1 次批量 IN SELECT，彻底消除 N+1
    assert len(product_select_sql) == 1, f"检测到多余 SELECT: {len(product_select_sql)}"

    async with db_manager.session_factory() as db:
        owner_rows = list(
            (
                await db.execute(
                    select(CommerceProduct).where(
                        CommerceProduct.workspace_id == owner_ws_id,
                        CommerceProduct.is_deleted == 0,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(owner_rows) == 45
        by_ext = {row.external_product_id: row for row in owner_rows}
        assert by_ext["sku_00"].title == "批内末条覆盖_00"
        assert by_ext["sku_05"].title == "批内末条覆盖_05"
        assert by_ext["sku_14"].title == "批内末条覆盖_14"
        assert by_ext["sku_20"].title == "批内末条覆盖_20"
        assert by_ext["sku_44"].title == "批内末条覆盖_44"
        assert by_ext["sku_01"].title == "新标题_01"
        assert by_ext["sku_30"].title == "新标题_30"

        # 确认其他工作空间的同 external_product_id 商品未被篡改
        other_row = (
            await db.execute(
                select(CommerceProduct).where(
                    CommerceProduct.workspace_id == other_ws_id,
                    CommerceProduct.external_product_id == "sku_00",
                    CommerceProduct.is_deleted == 0,
                )
            )
        ).scalar_one()
        assert other_row.title == "友商独立商品不可被串写"


@pytest.mark.asyncio
async def test_http_bearer_error_precision_and_douyin_payload_validation(
    client: httpx.AsyncClient,
    memory_queue: InMemoryQueueAdapter,
    test_settings: Settings,
) -> None:
    # 1. 非 Bearer 头返回精确 API_KEY_MISSING；错误 Bearer Key 返回 API_KEY_INVALID
    r_basic = await client.post(
        "/v1/knowledge/chunks",
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
        json=[{"content": "hello"}],
    )
    assert r_basic.status_code == 401
    assert r_basic.json()["error"]["code"] == "API_KEY_MISSING"

    r_invalid = await client.post(
        "/v1/knowledge/chunks",
        headers={"Authorization": "Bearer agk_live_nonexistent_token"},
        json=[{"content": "hello"}],
    )
    assert r_invalid.status_code == 401
    assert r_invalid.json()["error"]["code"] == "API_KEY_INVALID"

    # 2. 抖店 Webhook：缺少必填 shop_id 返回 400；携带未知扩展字段放行并完整透传入队
    secret = test_settings.douyin_webhook_secret.get_secret_value()
    ts = str(int(time.time()))

    bad_raw = json.dumps({"msg_id": "m_only"}).encode("utf-8")
    bad_sig = sign_hmac_sha256(secret, ts, bad_raw)
    r_bad = await client.post(
        "/webhooks/douyin/feige",
        headers={
            "Content-Type": "application/json",
            "X-Douyin-Timestamp": ts,
            "X-Douyin-Signature": bad_sig,
        },
        content=bad_raw,
    )
    assert r_bad.status_code == 400
    assert r_bad.json()["code"] == "INVALID_ARGUMENT"

    ext_payload = {
        "shop_id": "shop_ext_1",
        "msg_id": "msg_ext_1",
        "content": "请问发货地在哪里？",
        "platform_extra_tag": "feige_v2_beta",
    }
    ext_raw = json.dumps(ext_payload, ensure_ascii=False).encode("utf-8")
    ext_sig = sign_hmac_sha256(secret, ts, ext_raw)
    r_ext = await client.post(
        "/webhooks/douyin/feige",
        headers={
            "Content-Type": "application/json",
            "X-Douyin-Timestamp": ts,
            "X-Douyin-Signature": ext_sig,
        },
        content=ext_raw,
    )
    assert r_ext.status_code == 200
    assert r_ext.json() == {"code": 0, "msg": "success", "enqueued": True}
    assert memory_queue.enqueued[-1][1]["platform_extra_tag"] == "feige_v2_beta"
