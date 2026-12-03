"""结构化日志递归脱敏、Uvicorn/ARQ 日志接管与 Prometheus 防高基数指标单元测试。"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import structlog
from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry
from starlette.types import Message, Receive, Scope, Send

from core.logging import (
    CIRCULAR_REF_PLACEHOLDER,
    MANAGED_STDLIB_LOGGERS,
    MAX_DEPTH_PLACEHOLDER,
    MAX_REDACTION_DEPTH,
    REDACTED_VALUE,
    _redact_sensitive,
    configure_logging,
)
from core.metrics import (
    UNMATCHED_ROUTE,
    MetricsMiddleware,
    PlatformMetrics,
    get_metrics,
    record_billing_blocked,
    record_guardrail_hit,
    record_llm_request,
    render_metrics,
)


@pytest.fixture
def restore_logging_state() -> Iterator[None]:
    """隔离测试期间对根日志、受管标准库 logger 及 structlog 全局配置的修改。"""
    root_logger = logging.getLogger()
    old_root_handlers = list(root_logger.handlers)
    old_root_level = root_logger.level
    old_structlog_config = structlog.get_config()

    managed_snapshot: dict[str, tuple[list[logging.Handler], int, bool]] = {}
    for name in MANAGED_STDLIB_LOGGERS:
        lg = logging.getLogger(name)
        managed_snapshot[name] = (list(lg.handlers), lg.level, lg.propagate)

    try:
        yield
    finally:
        root_logger.handlers.clear()
        for handler in old_root_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(old_root_level)

        for name, (handlers, level, propagate) in managed_snapshot.items():
            lg = logging.getLogger(name)
            lg.handlers.clear()
            for handler in handlers:
                lg.addHandler(handler)
            lg.setLevel(level)
            lg.propagate = propagate

        structlog.configure(**old_structlog_config)


def test_redact_sensitive_recursive_containers_and_whitelist() -> None:
    """验证深层嵌套 dict/list/tuple 递归脱敏、白名单保留及不篡改调用方原始对象。"""
    shared_payload = {
        "api_key": "sk-shared-secret-value",
        "key_id": "kid_shared_01",
    }
    original_headers = {
        "Authorization": "Bearer raw-jwt-credential",
        "X-Api-Key": "sk-header-value",
        "X-Request-Id": "req_123456",
    }
    event: dict[str, Any] = {
        "event": "upstream_call",
        "headers": original_headers,
        "payload": {
            "credentials": {
                "api_key": "sk-live-secret-999",
                "apikey": "ak-nested-888",
                "client_secret": "sec-nested-777",
                "access_token": "tok-nested-666",
                "password": "pwd-nested-555",
            },
            "items": [
                {"token": "tok-in-list", "key_prefix": "sk-live"},
                (
                    "safe-literal",
                    {
                        "secret": "sec-in-tuple",
                        "key_masked": "sk-****999",
                        "prompt_tokens": 128,
                        "completion_tokens": 64,
                    },
                ),
            ],
            "branch_a": shared_payload,
            "branch_b": shared_payload,
        },
        "extra": ({"authorization": "Basic abcdef"}, {"key_id": "kid_top_01"}),
        "key_id": "kid_root",
        "key_prefix": "sk-prod",
        "key_masked": "sk-****abcd",
        "prompt_tokens": 256,
        "completion_tokens": 99,
    }

    redacted = _redact_sensitive(None, "info", event)

    # 顶层与嵌套敏感字段全部脱敏
    assert redacted["headers"]["Authorization"] == REDACTED_VALUE
    assert redacted["headers"]["X-Api-Key"] == REDACTED_VALUE
    assert redacted["headers"]["X-Request-Id"] == "req_123456"

    creds = redacted["payload"]["credentials"]
    assert creds == {
        "api_key": REDACTED_VALUE,
        "apikey": REDACTED_VALUE,
        "client_secret": REDACTED_VALUE,
        "access_token": REDACTED_VALUE,
        "password": REDACTED_VALUE,
    }

    # list 与 tuple 保持各自容器类型且元素递归脱敏
    assert isinstance(redacted["payload"]["items"], list)
    assert redacted["payload"]["items"][0] == {
        "token": REDACTED_VALUE,
        "key_prefix": "sk-live",
    }
    assert isinstance(redacted["payload"]["items"][1], tuple)
    assert redacted["payload"]["items"][1] == (
        "safe-literal",
        {
            "secret": REDACTED_VALUE,
            "key_masked": "sk-****999",
            "prompt_tokens": 128,
            "completion_tokens": 64,
        },
    )

    # 非循环共享引用（DAG）两侧均正常脱敏而非误判为循环引用
    assert redacted["payload"]["branch_a"] == {
        "api_key": REDACTED_VALUE,
        "key_id": "kid_shared_01",
    }
    assert redacted["payload"]["branch_b"] == {
        "api_key": REDACTED_VALUE,
        "key_id": "kid_shared_01",
    }
    assert redacted["extra"] == (
        {"authorization": REDACTED_VALUE},
        {"key_id": "kid_top_01"},
    )

    # 全部白名单非敏感字段保留原值
    assert redacted["key_id"] == "kid_root"
    assert redacted["key_prefix"] == "sk-prod"
    assert redacted["key_masked"] == "sk-****abcd"
    assert redacted["prompt_tokens"] == 256
    assert redacted["completion_tokens"] == 99

    # 原始对象保持未被原地篡改
    assert original_headers["Authorization"] == "Bearer raw-jwt-credential"
    assert shared_payload["api_key"] == "sk-shared-secret-value"


def test_redact_sensitive_circular_reference_and_max_depth() -> None:
    """验证循环引用与超深嵌套安全收敛，不触发 RecursionError 且不泄露深层密钥。"""
    cyclic_dict: dict[str, Any] = {"token": "tok-cycle-secret", "name": "node"}
    cyclic_dict["self"] = cyclic_dict

    cyclic_list: list[Any] = [{"api_key": "sk-list-cycle"}]
    cyclic_list.append(cyclic_list)

    # 构造超过 MAX_REDACTION_DEPTH 层的嵌套字典，最深处放入敏感字段
    deep_sensitive_marker = "ultra-deep-masked-marker"
    deep_node: dict[str, Any] = {"secret": deep_sensitive_marker}
    for level in range(MAX_REDACTION_DEPTH + 6):
        deep_node = {f"level_{level}": deep_node}

    event: dict[str, Any] = {
        "event": "cycle_and_depth_check",
        "cyclic_dict": cyclic_dict,
        "cyclic_list": cyclic_list,
        "deep": deep_node,
    }
    event["root_self"] = event

    redacted = _redact_sensitive(None, "warning", event)

    assert redacted["root_self"] == CIRCULAR_REF_PLACEHOLDER
    assert redacted["cyclic_dict"] == {
        "token": REDACTED_VALUE,
        "name": "node",
        "self": CIRCULAR_REF_PLACEHOLDER,
    }
    assert redacted["cyclic_list"] == [
        {"api_key": REDACTED_VALUE},
        CIRCULAR_REF_PLACEHOLDER,
    ]

    # 结果可直接 JSON 序列化，深层敏感值被最大深度护栏截断且不泄露
    serialized = json.dumps(redacted, ensure_ascii=False)
    assert MAX_DEPTH_PLACEHOLDER in serialized
    assert deep_sensitive_marker not in serialized
    assert "tok-cycle-secret" not in serialized
    assert "sk-list-cycle" not in serialized


def test_configure_logging_takes_over_uvicorn_and_arq_with_json_in_prod(
    restore_logging_state: None,
) -> None:
    """验证生产配置统一接管 uvicorn/arq 日志处理器并输出脱敏后的 JSON。"""
    # 模拟 Uvicorn 与 ARQ 启动后各自挂载独立 handler 且关闭传播
    for name in MANAGED_STDLIB_LOGGERS:
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.addHandler(logging.NullHandler())
        lg.propagate = False

    # 保持单参数调用向后兼容（默认 app_env="prod" -> JSON 输出）
    configure_logging("INFO")

    assert _redact_sensitive in structlog.get_config()["processors"]

    root_logger = logging.getLogger()
    assert len(root_logger.handlers) == 1
    handler = root_logger.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    assert isinstance(handler.formatter, structlog.stdlib.ProcessorFormatter)

    for name in MANAGED_STDLIB_LOGGERS:
        lg = logging.getLogger(name)
        assert lg.handlers == []
        assert lg.propagate is True

    # 重定向根 handler 流到内存缓冲区验证 JSON 格式与脱敏效果
    buffer = io.StringIO()
    handler.setStream(buffer)

    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d',
        "127.0.0.1",
        "POST",
        "/v1/agents/123/chat",
        "1.1",
        200,
        extra={"headers": {"Authorization": "Bearer raw-access-token"}},
    )
    logging.getLogger("arq").info(
        "job_finished",
        extra={
            "payload": {
                "api_key": "sk-arq-worker-secret",
                "prompt_tokens": 42,
            }
        },
    )
    structlog.get_logger("tests.logging.prod").info(
        "structlog_event",
        extra={"password": "super-secret-password", "key_masked": "sk-****7788"},
    )

    lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
    assert len(lines) == 3

    parsed = [json.loads(line) for line in lines]

    uvicorn_record = parsed[0]
    assert uvicorn_record["logger"] == "uvicorn.access"
    assert uvicorn_record["level"] == "info"
    assert 'POST /v1/agents/123/chat HTTP/1.1" 200' in uvicorn_record["event"]
    assert uvicorn_record["headers"]["Authorization"] == REDACTED_VALUE

    arq_record = parsed[1]
    assert arq_record["logger"] == "arq"
    assert arq_record["event"] == "job_finished"
    assert arq_record["payload"]["api_key"] == REDACTED_VALUE
    assert arq_record["payload"]["prompt_tokens"] == 42

    struct_record = parsed[2]
    assert struct_record["logger"] == "tests.logging.prod"
    assert struct_record["event"] == "structlog_event"
    assert struct_record["extra"]["password"] == REDACTED_VALUE
    assert struct_record["extra"]["key_masked"] == "sk-****7788"


def test_configure_logging_uses_console_renderer_in_dev(
    restore_logging_state: None,
) -> None:
    """验证 dev 环境切换为 ConsoleRenderer 且敏感字段依然被脱敏。"""
    configure_logging("DEBUG", app_env="dev")

    root_logger = logging.getLogger()
    handler = root_logger.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    assert isinstance(handler.formatter, structlog.stdlib.ProcessorFormatter)
    assert any(
        isinstance(proc, structlog.dev.ConsoleRenderer) for proc in handler.formatter.processors
    )

    buffer = io.StringIO()
    handler.setStream(buffer)
    structlog.get_logger("tests.logging.dev").debug(
        "local_dev_event",
        headers={"Authorization": "Bearer dev-secret-value"},
        key_id="kid_dev_1",
    )

    output = buffer.getvalue()
    assert "local_dev_event" in output
    assert "kid_dev_1" in output
    assert REDACTED_VALUE in output
    assert "dev-secret-value" not in output


@pytest.mark.asyncio
async def test_metrics_middleware_route_template_unmatched_and_metrics_skip() -> None:
    """验证 MetricsMiddleware 按路由模板采集防高基数、未匹配归为 __unmatched__ 并跳过 /metrics。"""
    registry = CollectorRegistry(auto_describe=True)
    app = FastAPI()
    app.add_middleware(MetricsMiddleware, registry=registry)

    @app.post("/v1/agents/{agent_id}/chat")
    async def chat_endpoint(agent_id: str) -> dict[str, str]:
        return {"agent_id": agent_id}

    @app.get("/v1/boom/{item_id}")
    async def boom_endpoint(item_id: str) -> dict[str, str]:
        raise RuntimeError(f"boom-{item_id}")

    @app.get("/metrics")
    async def metrics_endpoint() -> Response:
        payload, content_type = render_metrics(registry)
        return Response(content=payload, media_type=content_type)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r1 = await client.post("/v1/agents/1000000001/chat")
        r2 = await client.post("/v1/agents/9999999999/chat")
        assert r1.status_code == 200
        assert r2.status_code == 200

        r_404_a = await client.get("/v1/unknown/111111")
        r_404_b = await client.get("/not/a/real/path/222222")
        assert r_404_a.status_code == 404
        assert r_404_b.status_code == 404

        r_500 = await client.get("/v1/boom/888888")
        assert r_500.status_code == 500

        # 多次抓取 /metrics 自身不应被计入 http_requests_total
        m1 = await client.get("/metrics")
        m2 = await client.get("/metrics")
        assert m1.status_code == 200
        assert m2.status_code == 200
        assert m2.headers["content-type"].startswith("text/plain")
        text = m2.text

    # 1. 路由标签必须为模板而非真实雪花 ID
    assert (
        registry.get_sample_value(
            "http_requests_total",
            {"method": "POST", "route": "/v1/agents/{agent_id}/chat", "status_code": "200"},
        )
        == 2.0
    )
    assert (
        registry.get_sample_value(
            "http_request_duration_seconds_count",
            {"method": "POST", "route": "/v1/agents/{agent_id}/chat"},
        )
        == 2.0
    )
    assert "1000000001" not in text
    assert "9999999999" not in text

    # 2. 未匹配路由统一聚合至 __unmatched__
    assert (
        registry.get_sample_value(
            "http_requests_total",
            {"method": "GET", "route": UNMATCHED_ROUTE, "status_code": "404"},
        )
        == 2.0
    )
    assert "111111" not in text
    assert "222222" not in text

    # 3. 500 异常路由仍按模板聚合记录
    assert (
        registry.get_sample_value(
            "http_requests_total",
            {"method": "GET", "route": "/v1/boom/{item_id}", "status_code": "500"},
        )
        == 1.0
    )
    assert "888888" not in text

    # 4. /metrics 自身采集被跳过
    assert (
        registry.get_sample_value(
            "http_requests_total",
            {"method": "GET", "route": "/metrics", "status_code": "200"},
        )
        is None
    )
    assert 'route="/metrics"' not in text


@pytest.mark.asyncio
async def test_metrics_middleware_normalizes_nonstandard_method_and_skips_non_http() -> None:
    """验证非 HTTP scope 透传不采集，非标准 HTTP 方法归为 OTHER 防高基数。"""
    registry = CollectorRegistry(auto_describe=True)
    received_scopes: list[str] = []

    async def dummy_app(scope: Scope, receive: Receive, send: Send) -> None:
        received_scopes.append(str(scope["type"]))
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

    middleware = MetricsMiddleware(dummy_app, registry=registry)

    async def dummy_receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def dummy_send(message: Message) -> None:
        return None

    await middleware({"type": "lifespan"}, dummy_receive, dummy_send)
    await middleware(
        {"type": "http", "method": "WEIRD_SCANNER_METHOD_99", "path": "/probe/1"},
        dummy_receive,
        dummy_send,
    )

    assert received_scopes == ["lifespan", "http"]
    assert (
        registry.get_sample_value(
            "http_requests_total",
            {"method": "OTHER", "route": UNMATCHED_ROUTE, "status_code": "204"},
        )
        == 1.0
    )


def test_business_metrics_helpers_and_render_metrics() -> None:
    """验证业务指标助手与 render_metrics 导出完整 Prometheus 指标文本。"""
    registry = CollectorRegistry(auto_describe=True)
    metrics_a = get_metrics(registry)
    metrics_b = get_metrics(registry)
    assert metrics_a is metrics_b
    assert isinstance(metrics_a, PlatformMetrics)

    record_llm_request(mode="hosted", status="ok", duration_seconds=0.42, registry=registry)
    record_llm_request("hosted", "ok", 0.18, registry=registry)
    record_llm_request(mode="byok", status="timeout", duration_seconds=6.0, registry=registry)
    record_billing_blocked("HOSTED_CREDITS_EXHAUSTED", registry=registry)
    record_billing_blocked("BYOK_SUBSCRIPTION_EXPIRED", registry=registry)
    record_guardrail_hit("PRIVATE_REDIRECT", registry=registry)
    record_guardrail_hit("PRIVATE_REDIRECT", registry=registry)

    assert (
        registry.get_sample_value("llm_requests_total", {"mode": "hosted", "status": "ok"}) == 2.0
    )
    assert (
        registry.get_sample_value("llm_requests_total", {"mode": "byok", "status": "timeout"})
        == 1.0
    )
    assert (
        registry.get_sample_value("llm_request_duration_seconds_count", {"mode": "hosted"}) == 2.0
    )
    assert registry.get_sample_value(
        "llm_request_duration_seconds_sum", {"mode": "hosted"}
    ) == pytest.approx(0.60)
    assert (
        registry.get_sample_value("billing_blocked_total", {"code": "HOSTED_CREDITS_EXHAUSTED"})
        == 1.0
    )
    assert (
        registry.get_sample_value("billing_blocked_total", {"code": "BYOK_SUBSCRIPTION_EXPIRED"})
        == 1.0
    )
    assert (
        registry.get_sample_value("guardrail_hits_total", {"rule_code": "PRIVATE_REDIRECT"}) == 2.0
    )

    payload, content_type = render_metrics(registry)
    assert content_type == CONTENT_TYPE_LATEST
    decoded = payload.decode("utf-8")
    assert 'llm_requests_total{mode="hosted",status="ok"} 2.0' in decoded
    assert 'llm_requests_total{mode="byok",status="timeout"} 1.0' in decoded
    assert 'billing_blocked_total{code="HOSTED_CREDITS_EXHAUSTED"} 1.0' in decoded
    assert 'guardrail_hits_total{rule_code="PRIVATE_REDIRECT"} 2.0' in decoded
    assert "llm_request_duration_seconds_bucket" in decoded
