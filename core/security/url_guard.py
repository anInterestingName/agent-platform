"""出站 HTTP 目标 URL 安全守卫（防止商家自定义 Webhook 与 BYOK Base URL 引发 SSRF）。"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

from core.errors import AppError, ErrorCode

type HostResolver = Callable[[str, int], Awaitable[list[str]]]

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata.goog",
        "169.254.169.254",
    }
)
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local")


def _is_forbidden_ip(ip_str: str) -> bool:
    """判定 IPv4/IPv6（含 IPv4-mapped IPv6）是否属于内网、回环、链路本地或保留网段。"""
    addr = ipaddress.ip_address(ip_str)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_outbound_url(
    url: str,
    *,
    allow_http: bool = False,
    allow_private: bool = False,
) -> str:
    """静态校验出站 URL 的协议、凭据与字面量主机地址，返回规范化 URL。"""
    candidate = url.strip()
    if not candidate:
        raise AppError(ErrorCode.UNSAFE_OUTBOUND_URL, "出站 URL 不能为空", http_status=400)

    parsed = urlparse(candidate)
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if parsed.scheme.lower() not in allowed_schemes:
        scheme_hint = "https/http" if allow_http else "https"
        raise AppError(
            ErrorCode.UNSAFE_OUTBOUND_URL,
            f"仅允许使用 {scheme_hint} 协议的出站地址",
            http_status=400,
        )

    if parsed.username is not None or parsed.password is not None:
        raise AppError(
            ErrorCode.UNSAFE_OUTBOUND_URL,
            "出站地址不允许内嵌认证凭据",
            http_status=400,
        )

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise AppError(ErrorCode.UNSAFE_OUTBOUND_URL, "出站地址缺少有效主机名", http_status=400)

    if not allow_private:
        if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(_BLOCKED_HOST_SUFFIXES):
            raise AppError(
                ErrorCode.UNSAFE_OUTBOUND_URL,
                "禁止访问本地或保留元数据主机地址",
                http_status=400,
            )
        try:
            if _is_forbidden_ip(hostname):
                raise AppError(
                    ErrorCode.UNSAFE_OUTBOUND_URL,
                    "禁止访问内网、回环或保留 IP 地址",
                    http_status=400,
                )
        except ValueError:
            # 非字面量 IP，进入域名路径，将在运行期 DNS 解析阶段二次核验 IP
            pass

    return candidate


async def _default_resolve_host(hostname: str, port: int) -> list[str]:
    """异步解析目标域名对应的全部 IPv4/IPv6 地址。"""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip = str(sockaddr[0])
        if ip not in ips:
            ips.append(ip)
    return ips


async def assert_safe_outbound_target(
    url: str,
    *,
    allow_http: bool = False,
    allow_private: bool = False,
    resolver: HostResolver | None = None,
) -> str:
    """运行期异步复核目标 URL 及 DNS 解析结果，防止 DNS Rebinding 与存量脏地址 SSRF。"""
    normalized = validate_outbound_url(url, allow_http=allow_http, allow_private=allow_private)
    if allow_private:
        return normalized

    parsed = urlparse(normalized)
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)

    # 字面量 IP 已在静态校验通过，直接返回
    try:
        ipaddress.ip_address(hostname)
        return normalized
    except ValueError:
        pass

    resolve_fn = resolver or _default_resolve_host
    try:
        resolved_ips = await resolve_fn(hostname, port)
    except OSError as exc:
        raise AppError(
            ErrorCode.UNSAFE_OUTBOUND_URL,
            "无法解析目标出站主机地址",
            http_status=400,
        ) from exc

    if not resolved_ips:
        raise AppError(
            ErrorCode.UNSAFE_OUTBOUND_URL,
            "目标出站主机未返回可用 IP 地址",
            http_status=400,
        )

    for ip in resolved_ips:
        try:
            if _is_forbidden_ip(ip):
                raise AppError(
                    ErrorCode.UNSAFE_OUTBOUND_URL,
                    "目标出站域名解析到受限内网或保留地址",
                    http_status=400,
                )
        except ValueError as exc:
            raise AppError(
                ErrorCode.UNSAFE_OUTBOUND_URL,
                "目标出站主机解析到无效 IP 地址",
                http_status=400,
            ) from exc

    return normalized
