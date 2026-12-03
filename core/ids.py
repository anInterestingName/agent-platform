"""容器多副本安全的雪花算法 ID 生成器（与 go-blade BIGINT 主键风格对齐）。"""

from __future__ import annotations

import hashlib
import os
import socket
import threading
import time
import uuid

import redis.asyncio as aioredis
import structlog

_EPOCH_MS = 1704067200000  # 2024-01-01T00:00:00Z
_PROCESS_BOOT_UUID = uuid.uuid4().hex
_logger = structlog.get_logger(__name__)


def _get_local_ip(hostname: str) -> str:
    """安全获取本机 IP，解析受限或离线环境下回退至 127.0.0.1。"""
    try:
        return socket.gethostbyname(hostname)
    except OSError:
        return "127.0.0.1"


def _derive_fallback_node_id(
    *,
    hostname: str | None = None,
    local_ip: str | None = None,
    pid: int | None = None,
    boot_uuid: str | None = None,
) -> int:
    """结合主机名、本机 IP、进程号与进程启动随机 UUID 计算离线兜底节点号（0~1023）。"""
    if hostname is not None:
        host = hostname
    else:
        try:
            host = socket.gethostname()
        except OSError:
            host = "localhost"
    ip = local_ip if local_ip is not None else _get_local_ip(host)
    proc_id = pid if pid is not None else os.getpid()
    boot_id = boot_uuid if boot_uuid is not None else _PROCESS_BOOT_UUID
    raw = f"{host}:{ip}:{proc_id}:{boot_id}".encode()
    digest = hashlib.sha256(raw).digest()
    return int.from_bytes(digest[:4], "big") % 1024


class SnowflakeGenerator:
    """进程内线程安全的 64 位雪花 ID 生成器（保留时钟回拨保护）。"""

    def __init__(self, node_id: int | None = None) -> None:
        resolved = node_id if node_id is not None else _derive_fallback_node_id()
        self._node_id = resolved & 0x3FF
        self._seq = 0
        self._last_ts = -1
        self._lock = threading.Lock()

    @property
    def node_id(self) -> int:
        """返回当前生成器使用的 10 位节点号（0~1023）。"""
        return self._node_id

    def next_id(self) -> int:
        with self._lock:
            now_ms = int(time.time() * 1000)
            if now_ms < self._last_ts:
                # 时钟回拨保护：锁定在最近时间戳内继续递增序列号
                now_ms = self._last_ts
            if now_ms == self._last_ts:
                self._seq = (self._seq + 1) & 0xFFF
                if self._seq == 0:
                    while now_ms <= self._last_ts:
                        now_ms = int(time.time() * 1000)
            else:
                self._seq = 0
            self._last_ts = now_ms
            return ((now_ms - _EPOCH_MS) << 22) | (self._node_id << 12) | self._seq


_generator = SnowflakeGenerator()


def init_snowflake(node_id: int | None = None) -> int:
    """初始化并更新全局雪花 ID 生成器，返回最终生效的节点号（0~1023）。"""
    global _generator
    resolved = (node_id if node_id is not None else _derive_fallback_node_id()) & 0x3FF
    _generator = SnowflakeGenerator(node_id=resolved)
    return _generator.node_id


async def init_snowflake_from_redis(
    redis_url: str,
    service_name: str = "agent-platform",
    *,
    explicit_node_id: int | None = None,
) -> int:
    """按显式配置 -> Redis 原子 INCR -> 本地哈希兜底的顺序初始化雪花节点号。"""
    if explicit_node_id is not None:
        return init_snowflake(explicit_node_id)

    if not redis_url:
        fallback = _derive_fallback_node_id()
        _logger.warning(
            "snowflake_redis_url_empty_fallback",
            service_name=service_name,
            node_id=fallback,
        )
        return init_snowflake(fallback)

    client: aioredis.Redis | None = None
    try:
        client = aioredis.from_url(
            redis_url,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        redis_key = f"agent_platform:snowflake:node:{service_name}"
        allocated = int(await client.incr(redis_key)) % 1024
        return init_snowflake(allocated)
    except Exception as exc:
        fallback = _derive_fallback_node_id()
        _logger.warning(
            "snowflake_redis_alloc_failed_fallback",
            service_name=service_name,
            node_id=fallback,
            error=str(exc),
        )
        return init_snowflake(fallback)
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception as close_exc:
                _logger.debug(
                    "snowflake_redis_close_failed",
                    error_type=type(close_exc).__name__,
                )


def generate_id() -> int:
    """生成全局唯一 64 位整数主键。"""
    return _generator.next_id()
