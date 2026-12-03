"""双模限流器抽象与实现（进程内精确滑动窗口 + Redis 原子 Lua 窗口计数）。"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast

import redis.asyncio as aioredis
import structlog

logger = structlog.get_logger(__name__)

# 原子窗口计数与 PEXPIRE 脚本：保证并发读取、自增与 TTL 补齐在 Redis 单线程内原子完成
_REDIS_RATE_LIMIT_LUA = """
local key = KEYS[1]
local window_ms = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])

local current = tonumber(redis.call("GET", key) or "0")
if current >= limit then
    local pttl = redis.call("PTTL", key)
    if pttl < 0 then
        redis.call("PEXPIRE", key, window_ms)
        pttl = window_ms
    end
    return {0, current, pttl}
end

current = redis.call("INCR", key)
if current == 1 then
    redis.call("PEXPIRE", key, window_ms)
end
local pttl = redis.call("PTTL", key)
if pttl < 0 then
    redis.call("PEXPIRE", key, window_ms)
    pttl = window_ms
end
return {1, current, pttl}
"""


@dataclass(frozen=True)
class RateLimitDecision:
    """单次限流判定结果，供路由层映射 HTTP 429 与限流响应头。"""

    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


class RateLimiterPort(Protocol):
    """限流器端口协议（生产接 Redis，单测或无 Redis 环境可无缝切换内存实现）。"""

    async def check(
        self,
        *,
        key: str,
        limit: int,
        window_seconds: int = 60,
    ) -> RateLimitDecision:
        """检查 key 在当前窗口内是否允许本次请求，并返回剩余配额与重试等待秒数。"""
        ...

    async def close(self) -> None:
        """释放底层连接或缓存状态。"""
        ...


class InMemoryRateLimiter:
    """进程内精确滑动窗口限流器，基于 deque 与 asyncio.Lock 实现。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        max_tracked_keys: int = 10_000,
    ) -> None:
        self._clock = clock or time.monotonic
        self._max_tracked_keys = max(1, max_tracked_keys)
        self._buckets: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    async def check(
        self,
        *,
        key: str,
        limit: int,
        window_seconds: int = 60,
    ) -> RateLimitDecision:
        """按精确滑动窗口校验并记录本次访问时间戳。"""
        if window_seconds <= 0:
            raise ValueError("window_seconds 必须大于 0")
        if limit <= 0:
            return RateLimitDecision(
                allowed=False,
                limit=0,
                remaining=0,
                retry_after_seconds=window_seconds,
            )

        window = float(window_seconds)
        async with self._lock:
            now = self._clock()
            cutoff = now - window

            timestamps = self._buckets.get(key)
            if timestamps is not None:
                while timestamps and timestamps[0] <= cutoff:
                    timestamps.popleft()
                if not timestamps:
                    del self._buckets[key]
                    timestamps = None

            if timestamps is not None and len(timestamps) >= limit:
                wait_seconds = (timestamps[0] + window) - now
                retry_after = max(1, math.ceil(wait_seconds))
                return RateLimitDecision(
                    allowed=False,
                    limit=limit,
                    remaining=0,
                    retry_after_seconds=retry_after,
                )

            if timestamps is None:
                # 防止长时间运行堆积大量已过期空键
                if len(self._buckets) >= self._max_tracked_keys:
                    self._prune_expired(cutoff)
                timestamps = deque()
                self._buckets[key] = timestamps

            timestamps.append(now)
            remaining = max(0, limit - len(timestamps))
            return RateLimitDecision(
                allowed=True,
                limit=limit,
                remaining=remaining,
                retry_after_seconds=0,
            )

    def _prune_expired(self, cutoff: float) -> None:
        """清理所有记录均已过期的键，控制进程内存上界。"""
        stale_keys = [
            bucket_key
            for bucket_key, bucket in self._buckets.items()
            if not bucket or bucket[-1] <= cutoff
        ]
        for bucket_key in stale_keys:
            del self._buckets[bucket_key]

    async def close(self) -> None:
        """清空进程内限流窗口缓存。"""
        async with self._lock:
            self._buckets.clear()


class RedisRateLimiter:
    """基于 Redis 原子 Lua 脚本的分布式限流器，Redis 瞬态异常时自动降级放行。"""

    def __init__(
        self,
        redis_url: str,
        *,
        key_prefix: str = "ratelimit:",
        socket_timeout: float = 1.5,
        client: Any | None = None,
    ) -> None:
        self._redis_url = redis_url
        self._key_prefix = key_prefix
        self._socket_timeout = socket_timeout
        self._client: Any | None = client
        self._init_lock = asyncio.Lock()

    async def _get_client(self) -> Any:
        """按需懒初始化 Redis 异步连接，避免在应用导入期即触发网络 I/O。"""
        if self._client is not None:
            return self._client
        async with self._init_lock:
            if self._client is None:
                self._client = aioredis.from_url(
                    self._redis_url,
                    encoding="utf-8",
                    decode_responses=True,
                    socket_connect_timeout=self._socket_timeout,
                    socket_timeout=self._socket_timeout,
                )
            return self._client

    async def check(
        self,
        *,
        key: str,
        limit: int,
        window_seconds: int = 60,
    ) -> RateLimitDecision:
        """通过 Redis Lua 执行原子窗口计数与 PEXPIRE；Redis 异常时记录日志并安全放行。"""
        if window_seconds <= 0:
            raise ValueError("window_seconds 必须大于 0")
        if limit <= 0:
            return RateLimitDecision(
                allowed=False,
                limit=0,
                remaining=0,
                retry_after_seconds=window_seconds,
            )

        full_key = f"{self._key_prefix}{key}"
        window_ms = window_seconds * 1000

        try:
            client = await self._get_client()
            raw_result = await client.eval(
                _REDIS_RATE_LIMIT_LUA,
                1,
                full_key,
                window_ms,
                limit,
            )
            allowed_flag = int(raw_result[0])
            current_count = int(raw_result[1])
            pttl_ms = int(raw_result[2])
        except Exception as exc:
            # 严禁记录 redis_url 明文（可能含密码），Redis 抖动时放行避免全站雪崩
            logger.warning(
                "redis_rate_limit_degraded",
                key=key,
                limit=limit,
                window_seconds=window_seconds,
                error_type=type(exc).__name__,
            )
            return RateLimitDecision(
                allowed=True,
                limit=limit,
                remaining=max(0, limit - 1),
                retry_after_seconds=0,
            )

        if allowed_flag == 1:
            return RateLimitDecision(
                allowed=True,
                limit=limit,
                remaining=max(0, limit - current_count),
                retry_after_seconds=0,
            )

        retry_after = max(1, math.ceil(max(1, pttl_ms) / 1000.0))
        return RateLimitDecision(
            allowed=False,
            limit=limit,
            remaining=0,
            retry_after_seconds=retry_after,
        )

    async def close(self) -> None:
        """安全关闭 Redis 客户端连接。"""
        async with self._init_lock:
            client = self._client
            self._client = None
        if client is not None:
            aclose = getattr(client, "aclose", None)
            if callable(aclose):
                await cast(Awaitable[Any], aclose())
