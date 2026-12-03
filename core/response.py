"""分层响应模型、分页结构、全链路纯 ASGI Request-ID 中间件与全局异常收敛。"""

from __future__ import annotations

import re
import time
import uuid
from typing import Any

import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from core.errors import DEFAULT_ERROR_MESSAGES, AppError, ErrorCode

logger = structlog.get_logger(__name__)

# W3C Trace Context traceparent: version(2)-trace_id(32)-parent_id(16)-trace_flags(2)
_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_ZERO_TRACE_ID = "0" * 32
_ZERO_PARENT_ID = "0" * 16


class ConsoleResponse[T](BaseModel):
    """商家控制台统一信封响应结构（与 go-blade / Saber 前端拦截器契约对齐）。"""

    code: int = 200
    success: bool = True
    msg: str = "操作成功"
    data: T | None = None


class IPage[T](BaseModel):
    """标准分页响应结构（current 从 1 起，size 上限 100）。"""

    records: list[T]
    total: int
    size: int
    current: int
    pages: int


def make_page[T](records: list[T], *, total: int, current: int, size: int) -> IPage[T]:
    """构造标准分页结果并计算总页数。"""
    pages = (total + size - 1) // size if size > 0 else 0
    return IPage(records=records, total=total, size=size, current=current, pages=pages)


def console_ok[T](data: T, msg: str = "操作成功") -> ConsoleResponse[T]:
    """构造商家控制台成功响应。"""
    return ConsoleResponse(code=200, success=True, msg=msg, data=data)


def console_fail(code: int, msg: str) -> dict[str, Any]:
    """构造商家控制台失败响应体。"""
    return {"code": code, "success": False, "msg": msg, "data": None}


def get_request_id(request: Request) -> str:
    """获取当前请求绑定的全链路 Request-ID。"""
    return getattr(request.state, "request_id", "") or ""


def get_trace_id(request: Request) -> str:
    """获取当前请求从 W3C traceparent 提取的全链路 Trace-ID。"""
    return getattr(request.state, "trace_id", "") or ""


def _get_header_value(scope: Scope, target_name: bytes) -> str | None:
    """按大小写不敏感提取 ASGI scope 中的首个非空指定请求头值。"""
    for raw_name, raw_value in scope.get("headers", ()):
        if raw_name.lower() == target_name:
            value = raw_value.decode("latin-1").strip()
            if value:
                return value
    return None


def _extract_trace_id_from_traceparent(raw_value: str | None) -> str | None:
    """按 W3C Trace Context 规范从 traceparent 头提取合法 32 位小写十六进制 trace_id。"""
    if not raw_value:
        return None
    match = _TRACEPARENT_RE.match(raw_value.strip().lower())
    if match is None:
        return None
    version, trace_id, parent_id, _flags = match.groups()
    if version == "ff" or trace_id == _ZERO_TRACE_ID or parent_id == _ZERO_PARENT_ID:
        return None
    return trace_id


def _extract_client_ip(scope: Scope) -> str:
    """优先提取代理转发源 IP，回退至 ASGI scope.client 主机地址。"""
    forwarded_for = _get_header_value(scope, b"x-forwarded-for")
    if forwarded_for:
        first_ip = forwarded_for.split(",", 1)[0].strip()
        if first_ip:
            return first_ip
    real_ip = _get_header_value(scope, b"x-real-ip")
    if real_ip:
        return real_ip
    client = scope.get("client")
    if isinstance(client, (tuple, list)) and client and client[0]:
        return str(client[0])
    return ""


class RequestIDMiddleware:
    """纯 ASGI 中间件：透传/生成 X-Request-Id、解析 W3C traceparent 并输出结构化访问日志。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_req_id = _get_header_value(scope, b"x-request-id")
        if raw_req_id and "\r" not in raw_req_id and "\n" not in raw_req_id:
            req_id = raw_req_id
        else:
            req_id = f"req_{uuid.uuid4().hex[:16]}"

        trace_id = _extract_trace_id_from_traceparent(_get_header_value(scope, b"traceparent"))
        method = str(scope.get("method") or "")
        path = str(scope.get("path") or "")
        client_ip = _extract_client_ip(scope)

        state = scope.get("state")
        if not isinstance(state, dict):
            state = {}
            scope["state"] = state
        state["request_id"] = req_id
        if trace_id:
            state["trace_id"] = trace_id

        structlog.contextvars.clear_contextvars()
        bound_ctx: dict[str, Any] = {
            "request_id": req_id,
            "path": path,
            "method": method,
        }
        if trace_id:
            bound_ctx["trace_id"] = trace_id
        structlog.contextvars.bind_contextvars(**bound_ctx)

        start_ts = time.perf_counter()
        status_code = 500
        req_id_bytes = req_id.encode("latin-1")

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                headers = list(message.get("headers", ()))
                # 仅在下游未注入时追加 x-request-id，避免与错误处理器重复输出同名头
                if not any(k.lower() == b"x-request-id" for k, _ in headers):
                    headers.append((b"x-request-id", req_id_bytes))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            duration_ms = round((time.perf_counter() - start_ts) * 1000, 2)
            logger.info(
                "http_request_completed",
                method=method,
                path=path,
                status_code=status_code,
                duration_ms=duration_ms,
                client_ip=client_ip,
            )
            structlog.contextvars.clear_contextvars()


def _build_error_response(
    request: Request,
    *,
    http_status: int,
    code: str,
    message: str,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    """按接口面路径自动选择对应的规范错误响应格式。"""
    path = request.url.path
    req_id = get_request_id(request)
    headers: dict[str, str] = dict(extra_headers) if extra_headers else {}
    if req_id:
        headers["X-Request-Id"] = req_id

    if path.startswith("/console"):
        return JSONResponse(
            status_code=http_status,
            content=console_fail(http_status, message),
            headers=headers,
        )

    if path.startswith("/v1"):
        return JSONResponse(
            status_code=http_status,
            content={"error": {"code": code, "message": message, "request_id": req_id}},
            headers=headers,
        )

    # /internal/fulfillment 与 /webhooks 保持轻量精准响应供桥接或平台解析
    return JSONResponse(
        status_code=http_status,
        content={"code": code, "detail": message, "request_id": req_id},
        headers=headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """挂载全局异常收敛处理器，防止内部堆栈或敏感信息泄露。"""

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return _build_error_response(
            request,
            http_status=exc.http_status,
            code=exc.code,
            message=exc.message,
            extra_headers=exc.headers or None,
        )

    @app.exception_handler(IntegrityError)
    async def handle_integrity_error(request: Request, exc: IntegrityError) -> JSONResponse:
        logger.warning(
            "database_integrity_conflict",
            path=request.url.path,
            error_type=type(exc).__name__,
        )
        return _build_error_response(
            request,
            http_status=409,
            code=ErrorCode.CONFLICT.value,
            message=DEFAULT_ERROR_MESSAGES[ErrorCode.CONFLICT],
        )

    @app.exception_handler(HTTPException)
    async def handle_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict):
            code = str(exc.detail.get("code") or ErrorCode.INVALID_ARGUMENT.value)
            msg = str(exc.detail.get("message") or exc.detail.get("detail") or "请求处理失败")
        else:
            code = ErrorCode.INVALID_ARGUMENT.value
            msg = str(exc.detail) if exc.detail else "请求处理失败"
        return _build_error_response(request, http_status=exc.status_code, code=code, message=msg)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", []) if x != "body")
        reason = str(first.get("msg") or "参数格式不正确")
        msg = f"参数校验失败（{loc}）: {reason}" if loc else f"参数校验失败: {reason}"
        return _build_error_response(
            request,
            http_status=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message=msg,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        log_extra: dict[str, Any] = {
            "error_type": type(exc).__name__,
            "path": request.url.path,
            "request_id": get_request_id(request),
        }
        trace_id = get_trace_id(request)
        if trace_id:
            log_extra["trace_id"] = trace_id
        logger.exception("unhandled_server_error", **log_extra)
        return _build_error_response(
            request,
            http_status=500,
            code=ErrorCode.INTERNAL_ERROR.value,
            message=DEFAULT_ERROR_MESSAGES[ErrorCode.INTERNAL_ERROR],
        )
