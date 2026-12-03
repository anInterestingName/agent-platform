"""纯 ASGI 请求体大小上限中间件（同时校验 Content-Length 与流式 chunked 接收字节数）。"""

from __future__ import annotations

import asyncio
from typing import Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from core.errors import DEFAULT_ERROR_MESSAGES, ErrorCode
from core.response import console_fail


class _BodyTooLargeError(Exception):
    """内部流式拦截信号，用于在累计接收字节越界时立即中止下游读取。"""


def _normalize_prefix(prefix: str) -> str:
    """规整路径前缀格式，确保以单斜杠开头且非根路径不含尾部斜杠。"""
    cleaned = prefix.strip()
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    return cleaned.rstrip("/") or "/"


def _iter_header_values(scope: Scope, target_name: bytes) -> list[str]:
    """按大小写不敏感匹配提取 ASGI 请求头全部同名取值。"""
    values: list[str] = []
    for raw_name, raw_value in scope.get("headers", ()):
        if raw_name.lower() == target_name:
            values.append(raw_value.decode("latin-1").strip())
    return values


def _extract_request_id(scope: Scope) -> str:
    """优先从请求状态或 X-Request-Id 请求头提取链路标识。"""
    state = scope.get("state")
    if isinstance(state, dict):
        state_req_id = state.get("request_id")
        if isinstance(state_req_id, str) and state_req_id.strip():
            return state_req_id.strip()

    header_values = _iter_header_values(scope, b"x-request-id")
    for value in header_values:
        if value:
            return value
    return ""


class BodySizeLimitMiddleware:
    """纯 ASGI 请求体大小限制中间件，防止超大请求与 chunked 流式传输耗尽内存。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        default_max_bytes: int = 2 * 1024 * 1024,
        path_limits: dict[str, int] | None = None,
    ) -> None:
        if default_max_bytes <= 0:
            raise ValueError("default_max_bytes 必须大于 0")
        self.app = app
        self._default_max_bytes = default_max_bytes

        normalized: list[tuple[str, int]] = []
        for raw_prefix, limit_bytes in (path_limits or {}).items():
            if limit_bytes <= 0:
                raise ValueError(f"路径 {raw_prefix!r} 的请求体上限必须大于 0")
            normalized.append((_normalize_prefix(raw_prefix), limit_bytes))
        # 最长前缀优先命中，保证子路径定制配额覆盖更宽泛前缀
        normalized.sort(key=lambda item: len(item[0]), reverse=True)
        self._path_limits: tuple[tuple[str, int], ...] = tuple(normalized)

    def resolve_limit(self, path: str) -> int:
        """根据请求路径解析生效的字节上限。"""
        for prefix, limit_bytes in self._path_limits:
            if prefix == "/" or path == prefix or path.startswith(prefix + "/"):
                return limit_bytes
        return self._default_max_bytes

    def _build_too_large_response(self, scope: Scope, *, max_bytes: int) -> JSONResponse:
        """按接口面路径构造符合契约的 413 响应，并透传已有 X-Request-Id。"""
        path = str(scope.get("path") or "")
        req_id = _extract_request_id(scope)
        headers = {"X-Request-Id": req_id} if req_id else {}
        message = f"{DEFAULT_ERROR_MESSAGES[ErrorCode.PAYLOAD_TOO_LARGE]}（上限 {max_bytes} 字节）"

        content: dict[str, Any]
        if path.startswith("/console"):
            content = console_fail(413, message)
        elif path.startswith("/v1"):
            content = {
                "error": {
                    "code": ErrorCode.PAYLOAD_TOO_LARGE.value,
                    "message": message,
                    "request_id": req_id,
                }
            }
        else:
            content = {
                "code": ErrorCode.PAYLOAD_TOO_LARGE.value,
                "detail": message,
                "request_id": req_id,
            }

        return JSONResponse(status_code=413, content=content, headers=headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        max_bytes = self.resolve_limit(path)

        # 第一道防线：存在 Content-Length 且超限时直接拒绝，避免进入下游或分配内存
        for raw_len in _iter_header_values(scope, b"content-length"):
            try:
                declared_len = int(raw_len)
            except ValueError:
                continue
            if declared_len > max_bytes:
                response = self._build_too_large_response(scope, max_bytes=max_bytes)
                await response(scope, receive, send)
                return

        # 第二道防线：包装 receive 统计真实字节数，防止 chunked 编码或伪造头绕过
        received_bytes = 0
        body_too_large = False
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received_bytes, body_too_large
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"")
                received_bytes += len(chunk)
                if received_bytes > max_bytes:
                    body_too_large = True
                    raise _BodyTooLargeError
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            # 若已触发超限熔断但内层吞掉异常并尝试输出 500，屏蔽内层响应改由本中间件统一发 413
            if body_too_large and not response_started:
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except asyncio.CancelledError:
            raise
        except _BodyTooLargeError:
            if not response_started:
                response = self._build_too_large_response(scope, max_bytes=max_bytes)
                await response(scope, receive, send)
            return
        except Exception:
            # 当超限异常被内层框架包装（如 ExceptionGroup / 解析错误）时仍按 413 收口
            if body_too_large and not response_started:
                response = self._build_too_large_response(scope, max_bytes=max_bytes)
                await response(scope, receive, send)
                return
            raise

        if body_too_large and not response_started:
            response = self._build_too_large_response(scope, max_bytes=max_bytes)
            await response(scope, receive, send)
