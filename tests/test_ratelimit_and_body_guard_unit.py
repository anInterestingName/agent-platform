"""工单 04 单元测试：错误码、双模限流器与纯 ASGI 请求体大小上限中间件。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import Message

from core.errors import DEFAULT_ERROR_MESSAGES, AppError, ErrorCode
from core.response import RequestIDMiddleware, register_exception_handlers
from core.security.body_limit import BodySizeLimitMiddleware
from core.security.ratelimit import (
    InMemoryRateLimiter,
    RateLimitDecision,
    RedisRateLimiter,
)


def test_new_edge_error_codes_and_default_messages() -> None:
    expected = (
        ErrorCode.RATE_LIMITED,
        ErrorCode.ORIGIN_FORBIDDEN,
        ErrorCode.PAYLOAD_TOO_LARGE,
    )
    for code in expected:
        assert code in DEFAULT_ERROR_MESSAGES
        assert DEFAULT_ERROR_MESSAGES[code]
        err = AppError(code)
        assert err.code == code.value
        assert err.message == DEFAULT_ERROR_MESSAGES[code]


@pytest.mark.asyncio
async def test_in_memory_rate_limiter_sliding_window_and_isolation() -> None:
    now = 1000.0

    def fake_clock() -> float:
        return now

    limiter = InMemoryRateLimiter(clock=fake_clock)

    # 前 N=3 次全部通过，remaining 逐次递减
    d1 = await limiter.check(key="api_key:1", limit=3, window_seconds=60)
    assert d1 == RateLimitDecision(allowed=True, limit=3, remaining=2, retry_after_seconds=0)

    now = 1010.2
    d2 = await limiter.check(key="api_key:1", limit=3, window_seconds=60)
    assert d2 == RateLimitDecision(allowed=True, limit=3, remaining=1, retry_after_seconds=0)

    now = 1025.5
    d3 = await limiter.check(key="api_key:1", limit=3, window_seconds=60)
    assert d3 == RateLimitDecision(allowed=True, limit=3, remaining=0, retry_after_seconds=0)

    # 第 N+1 次被拒：最早记录在 1060.0 过期，当前 1025.5 -> 剩余 34.5 秒，向上取整 35 秒
    d4 = await limiter.check(key="api_key:1", limit=3, window_seconds=60)
    assert d4.allowed is False
    assert d4.limit == 3
    assert d4.remaining == 0
    assert d4.retry_after_seconds == 35

    # 不同 key 完全隔离，不受 api_key:1 超限影响
    other = await limiter.check(key="api_key:2", limit=3, window_seconds=60)
    assert other == RateLimitDecision(allowed=True, limit=3, remaining=2, retry_after_seconds=0)

    # 时间推进到最早记录刚好滑出窗口（1060.1 > 1000.0 + 60），释放 1 个名额
    now = 1060.1
    recovered = await limiter.check(key="api_key:1", limit=3, window_seconds=60)
    assert recovered == RateLimitDecision(allowed=True, limit=3, remaining=0, retry_after_seconds=0)

    # 再次立刻请求应被拒，此时最早记录是 1010.2 -> 1070.2 过期，剩余 10.1 秒 -> 11 秒
    denied_again = await limiter.check(key="api_key:1", limit=3, window_seconds=60)
    assert denied_again.allowed is False
    assert denied_again.retry_after_seconds == 11

    # 窗口全部过期后恢复满配额
    now = 1200.0
    full_reset = await limiter.check(key="api_key:1", limit=3, window_seconds=60)
    assert full_reset == RateLimitDecision(
        allowed=True, limit=3, remaining=2, retry_after_seconds=0
    )

    # close 后清空内部计数
    await limiter.close()
    after_close = await limiter.check(key="api_key:1", limit=3, window_seconds=60)
    assert after_close == RateLimitDecision(
        allowed=True, limit=3, remaining=2, retry_after_seconds=0
    )


@pytest.mark.asyncio
async def test_in_memory_rate_limiter_edge_arguments() -> None:
    limiter = InMemoryRateLimiter()
    with pytest.raises(ValueError, match="window_seconds"):
        await limiter.check(key="k", limit=5, window_seconds=0)

    zero_decision = await limiter.check(key="k", limit=0, window_seconds=30)
    assert zero_decision == RateLimitDecision(
        allowed=False, limit=0, remaining=0, retry_after_seconds=30
    )


@pytest.mark.asyncio
async def test_redis_rate_limiter_lua_decisions_and_degraded_fail_open() -> None:
    class FakeRedisClient:
        def __init__(self, responses: list[Any]) -> None:
            self._responses = list(responses)
            self.calls: list[tuple[Any, ...]] = []
            self.closed = False

        async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
            self.calls.append((script, numkeys, *args))
            outcome = self._responses.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        async def aclose(self) -> None:
            self.closed = True

    fake_client = FakeRedisClient(
        [
            [1, 1, 60000],
            [1, 2, 55000],
            [0, 2, 12300],
            ConnectionError("redis temporarily unreachable"),
        ]
    )
    limiter = RedisRateLimiter(
        "redis://:secret_pwd@localhost:6379/0",
        key_prefix="rl:test:",
        client=fake_client,
    )

    d1 = await limiter.check(key="k1", limit=2, window_seconds=60)
    assert d1 == RateLimitDecision(allowed=True, limit=2, remaining=1, retry_after_seconds=0)
    assert fake_client.calls[0][1] == 1
    assert fake_client.calls[0][2] == "rl:test:k1"
    assert fake_client.calls[0][3] == 60000
    assert fake_client.calls[0][4] == 2

    d2 = await limiter.check(key="k1", limit=2, window_seconds=60)
    assert d2 == RateLimitDecision(allowed=True, limit=2, remaining=0, retry_after_seconds=0)

    d3 = await limiter.check(key="k1", limit=2, window_seconds=60)
    assert d3 == RateLimitDecision(allowed=False, limit=2, remaining=0, retry_after_seconds=13)

    # Redis 瞬态异常时记录 warning 日志且降级放行，日志不得泄露 redis_url 密码
    import structlog.testing

    with structlog.testing.capture_logs() as captured:
        degraded = await limiter.check(key="k1", limit=2, window_seconds=60)
    assert degraded == RateLimitDecision(allowed=True, limit=2, remaining=1, retry_after_seconds=0)
    assert any(
        log.get("log_level") == "warning" and log.get("event") == "redis_rate_limit_degraded"
        for log in captured
    )
    assert "secret_pwd" not in str(captured)

    await limiter.close()
    assert fake_client.closed is True


def _build_body_limit_test_app(
    *,
    default_max_bytes: int = 64,
    path_limits: dict[str, int] | None = None,
    request_id_outer: bool | None = None,
) -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)
    if request_id_outer is False:
        # RequestIDMiddleware 在内层，BodySizeLimitMiddleware 在外层
        app.add_middleware(RequestIDMiddleware)
        app.add_middleware(
            BodySizeLimitMiddleware,
            default_max_bytes=default_max_bytes,
            path_limits=path_limits,
        )
    elif request_id_outer is True:
        # BodySizeLimitMiddleware 在内层，RequestIDMiddleware 在外层
        app.add_middleware(
            BodySizeLimitMiddleware,
            default_max_bytes=default_max_bytes,
            path_limits=path_limits,
        )
        app.add_middleware(RequestIDMiddleware)
    else:
        app.add_middleware(
            BodySizeLimitMiddleware,
            default_max_bytes=default_max_bytes,
            path_limits=path_limits,
        )

    @app.post("/v1/agents/chat")
    async def v1_chat(request: Request) -> dict[str, int]:
        body = await request.body()
        return {"bytes": len(body)}

    @app.post("/v1/products/sync")
    async def v1_products_sync(request: Request) -> dict[str, int]:
        body = await request.body()
        return {"bytes": len(body)}

    @app.post("/v1/products/sync-extra")
    async def v1_products_sync_extra(request: Request) -> dict[str, int]:
        body = await request.body()
        return {"bytes": len(body)}

    @app.post("/console/agents")
    async def console_agents(request: Request) -> dict[str, int]:
        body = await request.body()
        return {"bytes": len(body)}

    @app.post("/webhooks/douyin")
    async def webhooks_douyin(request: Request) -> dict[str, int]:
        body = await request.body()
        return {"bytes": len(body)}

    return app


def test_body_size_limit_middleware_is_pure_asgi() -> None:
    assert not issubclass(BodySizeLimitMiddleware, BaseHTTPMiddleware)


@pytest.mark.asyncio
async def test_body_limit_content_length_and_error_envelopes() -> None:
    app = _build_body_limit_test_app(
        default_max_bytes=64,
        path_limits={"/v1/products/sync": 256},
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. 恰好等于上限的正常体积请求通过
        ok_resp = await client.post("/v1/agents/chat", content=b"a" * 64)
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {"bytes": 64}

        # 2. /v1 超限 Content-Length 返回 /v1 规范 413 信封，并透传 X-Request-Id
        v1_resp = await client.post(
            "/v1/agents/chat",
            content=b"a" * 65,
            headers={"X-Request-Id": "req_v1_413"},
        )
        assert v1_resp.status_code == 413
        assert v1_resp.headers["X-Request-Id"] == "req_v1_413"
        v1_body = v1_resp.json()
        assert v1_body["error"]["code"] == ErrorCode.PAYLOAD_TOO_LARGE.value
        assert v1_body["error"]["request_id"] == "req_v1_413"
        assert "64" in v1_body["error"]["message"]

        # 3. /console 超限返回 console_fail(413, ...) 格式，并透传 X-Request-Id
        console_resp = await client.post(
            "/console/agents",
            content=b"b" * 100,
            headers={"X-Request-Id": "req_console_413"},
        )
        assert console_resp.status_code == 413
        assert console_resp.headers["X-Request-Id"] == "req_console_413"
        console_body = console_resp.json()
        assert console_body["code"] == 413
        assert console_body["success"] is False
        assert console_body["data"] is None
        assert "64" in console_body["msg"]

        # 4. 其他路径超限返回轻量 {"code": "PAYLOAD_TOO_LARGE", "detail": ...} 格式
        webhook_resp = await client.post(
            "/webhooks/douyin",
            content=b"c" * 100,
            headers={"X-Request-Id": "req_wh_413"},
        )
        assert webhook_resp.status_code == 413
        assert webhook_resp.headers["X-Request-Id"] == "req_wh_413"
        wh_body = webhook_resp.json()
        assert wh_body["code"] == ErrorCode.PAYLOAD_TOO_LARGE.value
        assert wh_body["request_id"] == "req_wh_413"
        assert "64" in wh_body["detail"]


@pytest.mark.asyncio
async def test_body_limit_path_custom_limits() -> None:
    app = _build_body_limit_test_app(
        default_max_bytes=64,
        path_limits={"/v1/products/sync": 256},
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 路径定制上限生效：150 字节在 /v1/products/sync 通过，超过 256 字节才被拦
        sync_ok = await client.post("/v1/products/sync", content=b"x" * 150)
        assert sync_ok.status_code == 200
        assert sync_ok.json() == {"bytes": 150}

        sync_over = await client.post("/v1/products/sync", content=b"x" * 257)
        assert sync_over.status_code == 413
        assert sync_over.json()["error"]["code"] == ErrorCode.PAYLOAD_TOO_LARGE.value

        # 仅共享字符串前缀而非路径段的 /v1/products/sync-extra 不应命中 /v1/products/sync
        extra_over = await client.post("/v1/products/sync-extra", content=b"x" * 100)
        assert extra_over.status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id_outer", [False, True])
async def test_body_limit_chunked_streaming_without_content_length(
    request_id_outer: bool,
) -> None:
    app = _build_body_limit_test_app(
        default_max_bytes=64,
        request_id_outer=request_id_outer,
    )
    transport = httpx.ASGITransport(app=app)

    async def oversized_chunks() -> AsyncIterator[bytes]:
        for _ in range(4):
            yield b"z" * 25

    async def valid_chunks() -> AsyncIterator[bytes]:
        yield b"a" * 30
        yield b"b" * 34

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 无 Content-Length 的 chunked 正常请求通过
        ok_resp = await client.post("/v1/agents/chat", content=valid_chunks())
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {"bytes": 64}

        # 无 Content-Length 的 chunked 超限请求在 /v1 返回 413（不误报 500）
        v1_resp = await client.post(
            "/v1/agents/chat",
            content=oversized_chunks(),
            headers={"X-Request-Id": "req_chunked_v1"},
        )
        assert v1_resp.status_code == 413
        assert v1_resp.headers["X-Request-Id"] == "req_chunked_v1"
        assert v1_resp.json()["error"]["code"] == ErrorCode.PAYLOAD_TOO_LARGE.value
        assert v1_resp.json()["error"]["request_id"] == "req_chunked_v1"

        # 无 Content-Length 的 chunked 超限请求在 /console 返回 413 console_fail 信封
        console_resp = await client.post(
            "/console/agents",
            content=oversized_chunks(),
            headers={"X-Request-Id": "req_chunked_console"},
        )
        assert console_resp.status_code == 413
        assert console_resp.headers["X-Request-Id"] == "req_chunked_console"
        assert console_resp.json()["code"] == 413
        assert console_resp.json()["success"] is False


@pytest.mark.asyncio
async def test_body_limit_stops_reading_after_overflow_and_passes_non_http_scopes() -> None:
    # 1. 非 HTTP scope 直接透传
    seen_scopes: list[str] = []

    async def dummy_app(scope: Any, receive: Any, send: Any) -> None:
        seen_scopes.append(scope["type"])
        if scope["type"] == "http":
            while True:
                msg = await receive()
                if not msg.get("more_body", False):
                    break

    middleware = BodySizeLimitMiddleware(dummy_app, default_max_bytes=50)

    async def noop_receive() -> Message:
        return {"type": "lifespan.startup"}

    async def noop_send(_message: Message) -> None:
        return None

    await middleware({"type": "lifespan"}, noop_receive, noop_send)
    assert seen_scopes == ["lifespan"]

    # 2. 流式 chunked 越界瞬间停止继续调用 receive，直接发 413
    chunks = [
        {"type": "http.request", "body": b"1" * 30, "more_body": True},
        {"type": "http.request", "body": b"2" * 30, "more_body": True},
        {"type": "http.request", "body": b"3" * 30, "more_body": False},
    ]
    read_count = 0

    async def chunk_receive() -> dict[str, Any]:
        nonlocal read_count
        msg = chunks[read_count]
        read_count += 1
        return msg

    sent_messages: list[Message] = []

    async def capture_send(message: Message) -> None:
        sent_messages.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/agents/chat",
        "headers": [(b"x-request-id", b"req_raw_asgi")],
    }
    await middleware(scope, chunk_receive, capture_send)

    # 第 2 块到达 60 > 50 立即熔断，第 3 块从未读取
    assert read_count == 2
    assert sent_messages[0]["type"] == "http.response.start"
    assert sent_messages[0]["status"] == 413
    resp_headers = {k.lower(): v for k, v in sent_messages[0]["headers"]}
    assert resp_headers[b"x-request-id"] == b"req_raw_asgi"
    payload = json.loads(sent_messages[1]["body"].decode("utf-8"))
    assert payload["error"]["code"] == ErrorCode.PAYLOAD_TOO_LARGE.value
    assert payload["error"]["request_id"] == "req_raw_asgi"
