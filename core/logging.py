"""结构化日志配置，内置递归敏感字段脱敏与标准库/Uvicorn/ARQ 统一日志接管。"""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping, MutableMapping
from typing import Any

import structlog

SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "authorization",
    "api_key",
    "apikey",
    "secret",
    "token",
    "password",
    "key",
)
SAFE_KEY_WHITELIST: frozenset[str] = frozenset(
    {
        "key_id",
        "key_prefix",
        "key_masked",
        "prompt_tokens",
        "completion_tokens",
    }
)
REDACTED_VALUE = "******"
CIRCULAR_REF_PLACEHOLDER = "<circular_ref>"
MAX_DEPTH_PLACEHOLDER = "<max_depth_exceeded>"
MAX_REDACTION_DEPTH = 12
MANAGED_STDLIB_LOGGERS: tuple[str, ...] = (
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "arq",
)


def _is_sensitive_key(key: Any) -> bool:
    """判断日志键名是否命中敏感词规则且不在非敏感白名单内。"""
    if isinstance(key, bytes):
        low = key.decode("latin-1", errors="ignore").lower()
    else:
        low = str(key).lower()
    if low in SAFE_KEY_WHITELIST:
        return False
    return any(tok in low for tok in SENSITIVE_KEY_TOKENS)


def _redact_value(
    value: Any,
    *,
    depth: int,
    max_depth: int,
    seen: set[int],
) -> Any:
    """对嵌套 Mapping、list、tuple 执行不可变递归脱敏，并防循环引用与过深嵌套。"""
    if not isinstance(value, (Mapping, list, tuple)):
        return value

    obj_id = id(value)
    if obj_id in seen:
        return CIRCULAR_REF_PLACEHOLDER

    # 超过最大递归深度时直接截断容器，既防止栈溢出也避免深层敏感字段逃逸
    if depth >= max_depth:
        return MAX_DEPTH_PLACEHOLDER

    seen.add(obj_id)
    try:
        if isinstance(value, Mapping):
            redacted_dict: dict[Any, Any] = {}
            for k, v in value.items():
                if _is_sensitive_key(k):
                    redacted_dict[k] = REDACTED_VALUE
                else:
                    redacted_dict[k] = _redact_value(
                        v,
                        depth=depth + 1,
                        max_depth=max_depth,
                        seen=seen,
                    )
            return redacted_dict
        if isinstance(value, list):
            return [
                _redact_value(item, depth=depth + 1, max_depth=max_depth, seen=seen)
                for item in value
            ]
        return tuple(
            _redact_value(item, depth=depth + 1, max_depth=max_depth, seen=seen) for item in value
        )
    finally:
        seen.discard(obj_id)


def _redact_sensitive(
    _: Any,
    __: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """递归过滤日志中的密钥、Token、密码与认证头，防止 BYOK Key 等凭据泄露。"""
    seen: set[int] = {id(event_dict)}
    try:
        redacted: dict[str, Any] = {}
        for k, v in event_dict.items():
            if _is_sensitive_key(k):
                redacted[k] = REDACTED_VALUE
            else:
                redacted[k] = _redact_value(
                    v,
                    depth=1,
                    max_depth=MAX_REDACTION_DEPTH,
                    seen=seen,
                )
        return redacted
    finally:
        seen.discard(id(event_dict))


def _resolve_log_level(level: str) -> int:
    """解析日志级别名称，非法值安全回退为 logging.INFO。"""
    candidate = getattr(logging, level.strip().upper(), logging.INFO)
    return candidate if isinstance(candidate, int) else logging.INFO


def configure_logging(level: str = "INFO", *, app_env: str = "prod") -> None:
    """初始化全局 structlog 并接管标准库、Uvicorn 与 ARQ 日志输出流。"""
    log_level = _resolve_log_level(level)
    normalized_env = app_env.strip().lower()
    renderer: structlog.types.Processor = (
        structlog.dev.ConsoleRenderer()
        if normalized_env == "dev"
        else structlog.processors.JSONRenderer(ensure_ascii=False)
    )

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        _redact_sensitive,
    ]

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[
            structlog.stdlib.ExtraAdder(),
            *shared_processors,
        ],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            renderer,
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(log_level)

    # 清除 Uvicorn / ARQ 自带处理器并开启向上传播，统一收口到根日志的 ProcessorFormatter
    for logger_name in MANAGED_STDLIB_LOGGERS:
        managed_logger = logging.getLogger(logger_name)
        managed_logger.handlers.clear()
        managed_logger.propagate = True
        managed_logger.setLevel(logging.NOTSET)

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=normalized_env != "test",
    )
