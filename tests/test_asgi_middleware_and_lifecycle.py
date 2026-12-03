"""工单 05 测试：纯 ASGI 中间件、Factory 零导入副作用、共享运行时装配与 Session/SSE 生命周期。"""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import AsyncGenerator, AsyncIterator, MutableMapping
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
import structlog
from arq.connections import RedisSettings
from arq.utils import import_string
from arq.worker import get_kwargs
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import Message

import apps.api.main as api_main
import apps.worker.main as worker_main
import apps.worker.tasks as worker_tasks
from apps.api.deps import InMemoryQueueAdapter, get_db
from apps.api.main import create_app
from apps.runtime import RuntimeBundle, build_runtime_bundle, close_runtime_bundle
from core.config import Settings
from core.db.base import DatabaseManager
from core.db.models import Agent, Workspace
from core.errors import DEFAULT_ERROR_MESSAGES, AppError, ErrorCode
from core.response import (
    RequestIDMiddleware,
    get_request_id,
    get_trace_id,
    register_exception_handlers,
)
from core.runtime.registry import BaseAgentRunner
from core.runtime.types import ChatInput, ChatResult, StreamEvent


def test_request_id_middleware_is_pure_asgi() -> None:
    """RequestIDMiddleware 必须为纯 ASGI 中间件，不继承 BaseHTTPMiddleware。"""
    assert not issubclass(RequestIDMiddleware, BaseHTTPMiddleware)


@pytest.mark.asyncio
async def test_request_id_middleware_passes_non_http_scopes() -> None:
    """非 HTTP scope（如 lifespan/websocket）应直接透传。"""
    seen_types: list[str] = []

    async def dummy_app(scope: Any, receive: Any, send: Any) -> None:
        seen_types.append(scope["type"])

    mw = RequestIDMiddleware(dummy_app)

    async def noop_receive() -> Message:
        return {"type": "lifespan.startup"}

    async def noop_send(_msg: Message) -> None:
        return None

    await mw({"type": "lifespan"}, noop_receive, noop_send)
    await mw({"type": "websocket", "path": "/ws"}, noop_receive, noop_send)
    assert seen_types == ["lifespan", "websocket"]


@pytest.mark.asyncio
async def test_pure_asgi_middleware_json_errors_sse_traceparent_and_access_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 JSON/4xx/5xx/SSE 均返回 X-Request-Id，解析 traceparent 并清空 contextvars。"""
    import core.response as response_mod

    app = FastAPI()
    app.add_middleware(RequestIDMiddleware)
    register_exception_handlers(app)

    captured_ctx: list[dict[str, Any]] = []

    @app.get("/v1/ok")
    async def ok_endpoint(request: Request) -> dict[str, str]:
        captured_ctx.append(dict(structlog.contextvars.get_contextvars()))
        return {
            "request_id": get_request_id(request),
            "trace_id": get_trace_id(request),
        }

    @app.get("/v1/bad")
    async def bad_endpoint() -> None:
        raise AppError(ErrorCode.INVALID_ARGUMENT, "参数非法", http_status=400)

    @app.get("/v1/boom")
    async def boom_endpoint() -> None:
        raise RuntimeError("sensitive-internal-secret")

    @app.get("/v1/stream")
    async def stream_endpoint(request: Request) -> StreamingResponse:
        async def gen() -> AsyncIterator[str]:
            # 验证 SSE 生成期间仍保留绑定好的 request_id 与 trace_id 上下文
            captured_ctx.append(dict(structlog.contextvars.get_contextvars()))
            yield f"event: ping\ndata: {get_request_id(request)}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    recorded_logs: list[dict[str, Any]] = []
    old_config = structlog.get_config()

    def capture_processor(
        _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
    ) -> MutableMapping[str, Any]:
        recorded_logs.append(dict(event_dict))
        raise structlog.DropEvent

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            capture_processor,
        ],
        cache_logger_on_first_use=False,
    )
    monkeypatch.setattr(response_mod, "logger", structlog.get_logger("core.response"))

    valid_trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    valid_traceparent = f"00-{valid_trace_id}-00f067aa0ba902b7-01"

    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            # 1. 正常 JSON + 合法 traceparent + X-Forwarded-For
            r_ok = await ac.get(
                "/v1/ok",
                headers={
                    "X-Request-Id": "req_custom_123",
                    "traceparent": valid_traceparent,
                    "X-Forwarded-For": "203.0.113.10, 10.0.0.1",
                },
            )
            assert r_ok.status_code == 200
            assert r_ok.headers["X-Request-Id"] == "req_custom_123"
            assert len(r_ok.headers.get_list("x-request-id")) == 1
            assert r_ok.json() == {"request_id": "req_custom_123", "trace_id": valid_trace_id}
            assert captured_ctx[-1]["request_id"] == "req_custom_123"
            assert captured_ctx[-1]["trace_id"] == valid_trace_id
            assert captured_ctx[-1]["method"] == "GET"
            assert captured_ctx[-1]["path"] == "/v1/ok"
            # 请求结束后 contextvars 必须已清空
            assert structlog.contextvars.get_contextvars() == {}

            # 2. 非法 traceparent（全零 trace_id）不应绑定 trace_id，且无 X-Request-Id 时自动生成
            r_invalid_tp = await ac.get(
                "/v1/ok",
                headers={"traceparent": f"00-{'0' * 32}-00f067aa0ba902b7-01"},
            )
            assert r_invalid_tp.status_code == 200
            assert r_invalid_tp.headers["X-Request-Id"].startswith("req_")
            assert r_invalid_tp.json()["trace_id"] == ""
            assert "trace_id" not in captured_ctx[-1]
            assert structlog.contextvars.get_contextvars() == {}

            # 3. 4xx 异常路径返回单一 X-Request-Id 且与响应体一致
            r_400 = await ac.get("/v1/bad", headers={"X-Request-Id": "req_err_400"})
            assert r_400.status_code == 400
            assert r_400.headers.get_list("x-request-id") == ["req_err_400"]
            assert r_400.json()["error"]["request_id"] == "req_err_400"
            assert structlog.contextvars.get_contextvars() == {}

            # 4. 5xx 异常路径返回 X-Request-Id 且不泄露敏感异常内容
            r_500 = await ac.get(
                "/v1/boom",
                headers={"X-Request-Id": "req_err_500", "traceparent": valid_traceparent},
            )
            assert r_500.status_code == 500
            assert r_500.headers.get_list("x-request-id") == ["req_err_500"]
            assert r_500.json()["error"]["request_id"] == "req_err_500"
            assert "sensitive-internal-secret" not in r_500.text
            assert structlog.contextvars.get_contextvars() == {}

            # 5. SSE 流式响应路径返回 X-Request-Id，且流内日志上下文完整、流后清空
            r_sse = await ac.get(
                "/v1/stream",
                headers={"X-Request-Id": "req_sse_001", "traceparent": valid_traceparent},
            )
            assert r_sse.status_code == 200
            assert r_sse.headers.get_list("x-request-id") == ["req_sse_001"]
            assert "data: req_sse_001" in r_sse.text
            assert captured_ctx[-1]["request_id"] == "req_sse_001"
            assert captured_ctx[-1]["trace_id"] == valid_trace_id
            assert structlog.contextvars.get_contextvars() == {}
    finally:
        structlog.configure(**old_config)

    # 校验结构化访问日志字段完整
    access_logs = [
        entry for entry in recorded_logs if entry.get("event") == "http_request_completed"
    ]
    assert len(access_logs) == 5

    first_access = access_logs[0]
    assert first_access["method"] == "GET"
    assert first_access["path"] == "/v1/ok"
    assert first_access["status_code"] == 200
    assert isinstance(first_access["duration_ms"], float)
    assert first_access["client_ip"] == "203.0.113.10"
    assert first_access["request_id"] == "req_custom_123"
    assert first_access["trace_id"] == valid_trace_id

    boom_access = [entry for entry in access_logs if entry.get("path") == "/v1/boom"][0]
    assert boom_access["status_code"] == 500
    assert boom_access["request_id"] == "req_err_500"


def test_api_main_has_no_module_level_app_or_import_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """apps.api.main 必须移除模块级 app 实例，导入时不创建 DatabaseManager 或读取全局配置。"""
    assert not hasattr(api_main, "app")

    def forbid_db_init(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("导入 apps.api.main 不应触发 DatabaseManager 初始化")

    def forbid_get_settings(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("导入 apps.api.main 不应触发 get_settings()")

    monkeypatch.setattr("core.db.base.DatabaseManager.__init__", forbid_db_init)
    monkeypatch.setattr("core.config.get_settings", forbid_get_settings)

    try:
        reloaded = importlib.reload(api_main)
        assert not hasattr(reloaded, "app")
        assert callable(reloaded.create_app)
    finally:
        # 恢复全局绑定后再重载，避免测试替身残留在模块命名空间中影响后续用例
        monkeypatch.undo()
        importlib.reload(api_main)


def test_worker_main_lazy_settings_without_import_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    test_settings: Settings,
) -> None:
    """导入 apps.worker.main 不触发 get_settings()，且完全兼容 arq WorkerSettings 加载协议。"""
    called = 0

    def counting_get_settings() -> Settings:
        nonlocal called
        called += 1
        return test_settings

    monkeypatch.setattr("core.config.get_settings", counting_get_settings)
    try:
        reloaded = importlib.reload(worker_main)
        assert called == 0

        # ARQ CLI 入口通过 import_string + get_kwargs 加载 WorkerSettings
        settings_cls = import_string("apps.worker.main.WorkerSettings")
        assert called == 1
        arq_kwargs = get_kwargs(settings_cls)
        assert arq_kwargs["on_startup"] is worker_tasks.startup
        assert arq_kwargs["on_shutdown"] is worker_tasks.shutdown
        redis_cfg = arq_kwargs["redis_settings"]
        assert isinstance(redis_cfg, RedisSettings)
        assert redis_cfg.host == "localhost"
        assert arq_kwargs["max_jobs"] == 20
        assert arq_kwargs["job_timeout"] == 30
        assert sys.modules["apps.worker.main"] is reloaded
    finally:
        monkeypatch.undo()
        importlib.reload(worker_main)


@pytest.mark.asyncio
async def test_factory_lifespan_closes_owned_resources_and_preserves_injected(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    """验证 create_app lifespan 仅释放容器自建资源，不关闭外部注入的 db_manager / http_client。"""
    # 1. 全部由容器自建：退出 lifespan 后应自动释放 http_client 与 db_manager
    owned_app = create_app(settings=test_settings)
    owned_bundle: RuntimeBundle = owned_app.state.runtime_bundle
    dispose_spy = AsyncMock(wraps=owned_bundle.db_manager.dispose)
    owned_bundle.db_manager.dispose = dispose_spy  # type: ignore[method-assign]

    async with owned_app.router.lifespan_context(owned_app):
        assert not owned_bundle.http_client.is_closed
    assert owned_bundle.http_client.is_closed
    dispose_spy.assert_awaited_once()

    # 2. 外部注入 db_manager 与 http_client：退出 lifespan 后不得关闭外部依赖
    ext_http = httpx.AsyncClient()
    ext_dispose_spy = AsyncMock()
    orig_dispose = db_manager.dispose
    db_manager.dispose = ext_dispose_spy  # type: ignore[method-assign]
    try:
        injected_app = create_app(
            settings=test_settings,
            db_manager=db_manager,
            queue=memory_queue,
            http_client=ext_http,
        )
        async with injected_app.router.lifespan_context(injected_app):
            assert not ext_http.is_closed
        assert not ext_http.is_closed
        ext_dispose_spy.assert_not_awaited()
    finally:
        db_manager.dispose = orig_dispose  # type: ignore[method-assign]
        await ext_http.aclose()


@pytest.mark.asyncio
async def test_get_db_rolls_back_on_exception(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    """get_db 依赖在业务抛出异常时必须自动 rollback，防止脏写残留。"""
    bundle = build_runtime_bundle(test_settings, db_manager=db_manager, queue=memory_queue)
    container = bundle.to_app_container()

    gen = cast(AsyncGenerator[AsyncSession, None], get_db(container))
    session = await anext(gen)
    rollback_spy = AsyncMock(wraps=session.rollback)
    session.rollback = rollback_spy  # type: ignore[method-assign]

    session.add(
        Workspace(
            blade_tenant_id="000000",
            owner_blade_user_id=777001,
            name="未提交应回滚工作空间",
            created_by=777001,
            updated_by=777001,
        )
    )
    await session.flush()

    with pytest.raises(RuntimeError, match="forced-db-failure"):
        await gen.athrow(RuntimeError("forced-db-failure"))

    rollback_spy.assert_awaited_once()
    await close_runtime_bundle(bundle)

    async with db_manager.session_factory() as verify_db:
        row = (
            await verify_db.execute(
                select(Workspace).where(Workspace.owner_blade_user_id == 777001)
            )
        ).scalar_one_or_none()
        assert row is None


@pytest.mark.asyncio
async def test_unknown_template_type_returns_400_template_unsupported(
    client: httpx.AsyncClient,
    db_manager: DatabaseManager,
) -> None:
    """未知 Agent template_type 必须返回 400 TEMPLATE_UNSUPPORTED 而非 500。"""
    dev_h = {"X-Dev-User-Id": "9301"}
    created = await client.post("/console/agents", headers=dev_h, json={"name": "异常模板客服"})
    assert created.status_code == 200
    agent_id = int(created.json()["data"]["id"])

    api_key = (
        await client.post(
            "/console/api-keys",
            headers=dev_h,
            json={"name": "tpl-key", "allowed_agent_ids": [agent_id]},
        )
    ).json()["data"]["api_key"]

    async with db_manager.session_factory() as db:
        agent = await db.get(Agent, agent_id)
        assert agent is not None
        agent.template_type = "nonexistent_vertical_v9"
        await db.commit()

    for stream_flag in (False, True):
        resp = await client.post(
            f"/v1/agents/{agent_id}/chat",
            headers={"Authorization": f"Bearer {api_key}", "X-Request-Id": "req_tpl_400"},
            json={
                "conversation_id": "conv_tpl_err",
                "end_user_id": "buyer_tpl",
                "stream": stream_flag,
                "message": {"text": "你好"},
            },
        )
        assert resp.status_code == 400
        assert resp.headers["X-Request-Id"] == "req_tpl_400"
        body = resp.json()
        assert body["error"]["code"] == ErrorCode.TEMPLATE_UNSUPPORTED.value
        assert "nonexistent_vertical_v9" in body["error"]["message"]


@pytest.mark.asyncio
async def test_sse_stream_uses_isolated_session_and_sanitizes_unhandled_error(
    test_settings: Settings,
    db_manager: DatabaseManager,
    memory_queue: InMemoryQueueAdapter,
) -> None:
    """SSE 流应使用独立 Session 并在未捕获异常时回滚且返回脱敏 event: error。"""
    app = create_app(
        settings=test_settings,
        db_manager=db_manager,
        queue=memory_queue,
    )

    opened_sessions: list[AsyncSession] = []
    rollback_spies: list[AsyncMock] = []
    orig_factory = db_manager.session_factory

    class TrackingSessionCtx:
        def __init__(self) -> None:
            self._inner = orig_factory()
            self._session: AsyncSession | None = None

        async def __aenter__(self) -> AsyncSession:
            session = await self._inner.__aenter__()
            self._session = session
            opened_sessions.append(session)
            spy = AsyncMock(wraps=session.rollback)
            session.rollback = spy  # type: ignore[method-assign]
            rollback_spies.append(spy)
            return session

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
            return await self._inner.__aexit__(exc_type, exc, tb)

    class CrashingRunner(BaseAgentRunner):
        template_type = "crashing_sse_template"

        def __init__(self) -> None:
            self.stream_session: AsyncSession | None = None

        async def run(self, db: AsyncSession, agent: Agent, inp: ChatInput) -> ChatResult:
            raise AssertionError("本用例仅覆盖 SSE 流式路径")

        async def stream(
            self, db: AsyncSession, agent: Agent, inp: ChatInput
        ) -> AsyncIterator[StreamEvent]:
            self.stream_session = db
            yield StreamEvent(event="status", data={"stage": "started"})
            raise RuntimeError("secret-sql-dsn-should-never-leak")

    crashing_runner = CrashingRunner()
    app.state.container.registry.register(crashing_runner)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        dev_h = {"X-Dev-User-Id": "9302"}
        agent_id = int(
            (await ac.post("/console/agents", headers=dev_h, json={"name": "SSE故障测试"})).json()[
                "data"
            ]["id"]
        )
        api_key = (
            await ac.post(
                "/console/api-keys",
                headers=dev_h,
                json={"name": "sse-err-key", "allowed_agent_ids": [agent_id]},
            )
        ).json()["data"]["api_key"]

        async with orig_factory() as db:
            agent = await db.get(Agent, agent_id)
            assert agent is not None
            agent.template_type = crashing_runner.template_type
            await db.commit()

        # 追踪本次 SSE 请求创建的全部 Session（路由依赖 1 个 + SSE 流内独立 1 个）
        db_manager.session_factory = lambda: TrackingSessionCtx()  # type: ignore[assignment]
        try:
            with structlog.testing.capture_logs() as captured_logs:
                resp = await ac.post(
                    f"/v1/agents/{agent_id}/chat",
                    headers={"Authorization": f"Bearer {api_key}", "X-Request-Id": "req_sse_boom"},
                    json={
                        "conversation_id": "conv_sse_boom",
                        "end_user_id": "buyer_sse_boom",
                        "stream": True,
                        "message": {"text": "触发流式异常"},
                    },
                )
        finally:
            db_manager.session_factory = orig_factory  # type: ignore[assignment]

    assert resp.status_code == 200
    assert resp.headers["X-Request-Id"] == "req_sse_boom"
    assert "event: status" in resp.text
    assert "event: error" in resp.text
    assert "secret-sql-dsn-should-never-leak" not in resp.text

    # 解析最后一个 error 事件体，确认严格脱敏为 INTERNAL_ERROR
    error_lines = [
        line.removeprefix("data: ").strip()
        for line in resp.text.splitlines()
        if line.startswith("data: ")
    ]
    error_payload = json.loads(error_lines[-1])
    assert error_payload == {
        "code": ErrorCode.INTERNAL_ERROR.value,
        "message": DEFAULT_ERROR_MESSAGES[ErrorCode.INTERNAL_ERROR],
    }

    # 验证 SSE 流使用的是独立 Session（与路由外层 get_db 不同），且异常后执行了 rollback
    assert len(opened_sessions) == 2
    assert crashing_runner.stream_session is opened_sessions[1]
    assert crashing_runner.stream_session is not opened_sessions[0]
    rollback_spies[1].assert_awaited()

    assert any(
        entry.get("event") == "sse_stream_unhandled_error" and entry.get("agent_id") == agent_id
        for entry in captured_logs
    )


@pytest.mark.asyncio
async def test_worker_startup_and_shutdown_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    test_settings: Settings,
    db_manager: DatabaseManager,
) -> None:
    """验证 Worker startup 调用日志脱敏与共享装配，shutdown 正确释放自有资源。"""
    log_calls: list[tuple[str, str]] = []
    orig_configure_logging = worker_tasks.configure_logging

    def spy_configure_logging(level: str = "INFO", *, app_env: str = "prod") -> None:
        log_calls.append((level, app_env))
        orig_configure_logging(level, app_env=app_env)

    monkeypatch.setattr(worker_tasks, "configure_logging", spy_configure_logging)

    # 场景 1：无外部注入时由 Worker 自己创建并负责在 shutdown 关闭全部资源
    worker_cfg = test_settings.model_copy(update={"snowflake_node_id": 77})
    ctx: dict[str, Any] = {"settings": worker_cfg}
    await worker_tasks.startup(ctx)
    assert log_calls == [(worker_cfg.log_level, worker_cfg.app_env)]
    from core import ids as core_ids
    from core.logging import _redact_sensitive

    assert core_ids._generator.node_id == 77
    assert _redact_sensitive in structlog.get_config()["processors"]
    assert isinstance(ctx["runtime_bundle"], RuntimeBundle)
    assert ctx["http_client"] is ctx["runtime_bundle"].http_client
    assert ctx["db_manager"] is ctx["runtime_bundle"].db_manager
    assert ctx["cs_runner"] is ctx["runtime_bundle"].registry.get("ecommerce_cs")

    dispose_spy = AsyncMock(wraps=ctx["db_manager"].dispose)
    ctx["db_manager"].dispose = dispose_spy

    await worker_tasks.shutdown(ctx)
    assert ctx["http_client"].is_closed is True
    dispose_spy.assert_awaited_once()

    # 场景 2：外部注入 db_manager 时，shutdown 仅关闭自建 http_client，不销毁外部 db_manager
    injected_dispose_spy = AsyncMock()
    orig_dispose = db_manager.dispose
    db_manager.dispose = injected_dispose_spy  # type: ignore[method-assign]
    try:
        ctx_injected: dict[str, Any] = {"settings": test_settings, "db_manager": db_manager}
        await worker_tasks.startup(ctx_injected)
        await worker_tasks.shutdown(ctx_injected)
        assert ctx_injected["http_client"].is_closed is True
        injected_dispose_spy.assert_not_awaited()
    finally:
        db_manager.dispose = orig_dispose  # type: ignore[method-assign]
