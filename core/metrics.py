"""Prometheus 指标注册、防高基数纯 ASGI 采集中间件与业务埋点助手。"""

from __future__ import annotations

import threading
import time
from collections.abc import Collection
from weakref import WeakKeyDictionary

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from starlette.types import ASGIApp, Message, Receive, Scope, Send

UNMATCHED_ROUTE = "__unmatched__"
DEFAULT_EXCLUDED_PATHS: tuple[str, ...] = ("/metrics",)
_STANDARD_HTTP_METHODS: frozenset[str] = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)
_HTTP_DURATION_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)
_LLM_DURATION_BUCKETS: tuple[float, ...] = (
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.0,
    4.0,
    6.0,
    10.0,
    30.0,
)

_REGISTRY_LOCK = threading.RLock()
_METRICS_BY_REGISTRY: WeakKeyDictionary[CollectorRegistry, PlatformMetrics] = WeakKeyDictionary()


class PlatformMetrics:
    """平台 Prometheus 指标集合，支持绑定独立 CollectorRegistry 以实现单测隔离。"""

    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry: CollectorRegistry = registry or CollectorRegistry(auto_describe=True)
        self.http_requests_total = Counter(
            "http_requests_total",
            "HTTP 请求总数（按方法、路由模板与状态码聚合）",
            labelnames=("method", "route", "status_code"),
            registry=self.registry,
        )
        self.http_request_duration_seconds = Histogram(
            "http_request_duration_seconds",
            "HTTP 请求处理耗时分布（秒）",
            labelnames=("method", "route"),
            buckets=_HTTP_DURATION_BUCKETS,
            registry=self.registry,
        )
        self.llm_requests_total = Counter(
            "llm_requests_total",
            "模型网关调用总数（按计费模式与执行状态聚合）",
            labelnames=("mode", "status"),
            registry=self.registry,
        )
        self.llm_request_duration_seconds = Histogram(
            "llm_request_duration_seconds",
            "模型网关调用耗时分布（秒）",
            labelnames=("mode",),
            buckets=_LLM_DURATION_BUCKETS,
            registry=self.registry,
        )
        self.billing_blocked_total = Counter(
            "billing_blocked_total",
            "双模计费与配额校验阻断总数（按业务错误码聚合）",
            labelnames=("code",),
            registry=self.registry,
        )
        self.guardrail_hits_total = Counter(
            "guardrail_hits_total",
            "合规护栏命中拦截总数（按规则码聚合）",
            labelnames=("rule_code",),
            registry=self.registry,
        )
        with _REGISTRY_LOCK:
            _METRICS_BY_REGISTRY[self.registry] = self

    def render(self) -> tuple[bytes, str]:
        """将当前注册表内的指标序列化为 Prometheus 暴露格式。"""
        return generate_latest(self.registry), CONTENT_TYPE_LATEST


DEFAULT_REGISTRY = CollectorRegistry(auto_describe=True)
DEFAULT_METRICS = PlatformMetrics(registry=DEFAULT_REGISTRY)

http_requests_total = DEFAULT_METRICS.http_requests_total
http_request_duration_seconds = DEFAULT_METRICS.http_request_duration_seconds
llm_requests_total = DEFAULT_METRICS.llm_requests_total
llm_request_duration_seconds = DEFAULT_METRICS.llm_request_duration_seconds
billing_blocked_total = DEFAULT_METRICS.billing_blocked_total
guardrail_hits_total = DEFAULT_METRICS.guardrail_hits_total


def get_metrics(registry: CollectorRegistry | None = None) -> PlatformMetrics:
    """按给定 CollectorRegistry 获取或懒初始化对应的指标集合，避免重复注册冲突。"""
    if registry is None:
        return DEFAULT_METRICS
    with _REGISTRY_LOCK:
        existing = _METRICS_BY_REGISTRY.get(registry)
        if existing is not None:
            return existing
        return PlatformMetrics(registry=registry)


def _resolve_metrics(
    *,
    metrics: PlatformMetrics | None,
    registry: CollectorRegistry | None,
) -> PlatformMetrics:
    """按显式指标容器 > 自定义注册表 > 默认注册表顺序解析目标指标集。"""
    if metrics is not None:
        return metrics
    return get_metrics(registry)


def _normalize_path(path: str) -> str:
    """规整路径尾斜杠，确保 /metrics 与 /metrics/ 均被准确匹配排除。"""
    cleaned = path.strip()
    if not cleaned:
        return "/"
    return cleaned.rstrip("/") or "/"


def _sanitize_label(value: str, *, fallback: str) -> str:
    """规整业务标签字符串，防止空白标签造成无意义时间序列。"""
    cleaned = str(value).strip()
    return cleaned if cleaned else fallback


def _normalize_method(raw_method: object) -> str:
    """将 HTTP 方法规整至标准集合，防止畸形方法名引发指标基数爆炸。"""
    method = str(raw_method or "").strip().upper()
    if method in _STANDARD_HTTP_METHODS:
        return method
    return "OTHER"


def _resolve_route_template(scope: Scope) -> str:
    """从 ASGI scope 提取路由模板路径，未命中任何路由时归为 __unmatched__。"""
    route = scope.get("route")
    if route is None:
        return UNMATCHED_ROUTE
    route_path = getattr(route, "path", None)
    if isinstance(route_path, str) and route_path:
        return route_path
    return UNMATCHED_ROUTE


def record_llm_request(
    mode: str,
    status: str,
    duration_seconds: float | None = None,
    *,
    metrics: PlatformMetrics | None = None,
    registry: CollectorRegistry | None = None,
) -> None:
    """记录一次模型调用计数及耗时（秒）。"""
    target = _resolve_metrics(metrics=metrics, registry=registry)
    safe_mode = _sanitize_label(mode, fallback="unknown")
    safe_status = _sanitize_label(status, fallback="unknown")
    target.llm_requests_total.labels(mode=safe_mode, status=safe_status).inc()
    if duration_seconds is not None and duration_seconds >= 0:
        target.llm_request_duration_seconds.labels(mode=safe_mode).observe(duration_seconds)


def record_billing_blocked(
    code: str,
    *,
    metrics: PlatformMetrics | None = None,
    registry: CollectorRegistry | None = None,
) -> None:
    """记录一次计费/配额/BYOK 鉴权阻断事件。"""
    target = _resolve_metrics(metrics=metrics, registry=registry)
    target.billing_blocked_total.labels(code=_sanitize_label(code, fallback="UNKNOWN")).inc()


def record_guardrail_hit(
    rule_code: str,
    *,
    metrics: PlatformMetrics | None = None,
    registry: CollectorRegistry | None = None,
) -> None:
    """记录一次合规护栏规则命中拦截事件。"""
    target = _resolve_metrics(metrics=metrics, registry=registry)
    target.guardrail_hits_total.labels(
        rule_code=_sanitize_label(rule_code, fallback="UNKNOWN")
    ).inc()


def render_metrics(registry: CollectorRegistry | None = None) -> tuple[bytes, str]:
    """渲染指定注册表（默认平台注册表）的 Prometheus 暴露载荷与 Content-Type。"""
    target_registry = registry if registry is not None else DEFAULT_REGISTRY
    return generate_latest(target_registry), CONTENT_TYPE_LATEST


class MetricsMiddleware:
    """纯 ASGI HTTP 指标采集中间件，仅使用路由模板标签并跳过 /metrics 自身。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        metrics: PlatformMetrics | None = None,
        registry: CollectorRegistry | None = None,
        excluded_paths: Collection[str] = DEFAULT_EXCLUDED_PATHS,
    ) -> None:
        self.app = app
        self._metrics = _resolve_metrics(metrics=metrics, registry=registry)
        self._excluded_paths: frozenset[str] = frozenset(
            _normalize_path(path) for path in excluded_paths
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_path = _normalize_path(str(scope.get("path") or ""))
        if raw_path in self._excluded_paths:
            await self.app(scope, receive, send)
            return

        method = _normalize_method(scope.get("method"))
        start_ts = time.perf_counter()
        status_code = 500

        async def send_with_metrics(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
            await send(message)

        try:
            await self.app(scope, receive, send_with_metrics)
        finally:
            duration_seconds = max(time.perf_counter() - start_ts, 0.0)
            # 仅在路由匹配完成后读取 route.path 模板，绝不使用含真实雪花 ID 的原始 path
            route_template = _resolve_route_template(scope)
            self._metrics.http_requests_total.labels(
                method=method,
                route=route_template,
                status_code=str(status_code),
            ).inc()
            self._metrics.http_request_duration_seconds.labels(
                method=method,
                route=route_template,
            ).observe(duration_seconds)
