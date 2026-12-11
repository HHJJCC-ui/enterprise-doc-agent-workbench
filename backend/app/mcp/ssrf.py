"""MCP HTTP 目标安全校验（SSRF 防护 + DNS pinning）。

为什么必须同时做两件事
----------------------
    只做"解析后检查 IP"会被 DNS rebinding 绕过：
    校验时返回公网 IP，httpx 真正建连时再次解析成内网 IP。
    本模块的 `check_target()` 返回**经过校验的 IP 列表**，
    `app/mcp/pinned_transport.py` 用它直接连接这些 IP：
    实际 TCP 连接不再自由解析原始域名；TLS SNI 与 HTTP Host 仍使用原始域名。

私有目标例外
------------
    旧的无边界开关 `MCP_ALLOW_PRIVATE_URLS` 已移除。
    现在只允许 `MCP_ALLOWED_PRIVATE_TARGETS` 中逐项列出的
    `scheme://host:port`，一项非法则全部拒绝（fail closed）。
    云元数据地址/域名即使在白名单中也一律拒绝。
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

ALLOWED_PRIVATE_TARGETS_ENV = "MCP_ALLOWED_PRIVATE_TARGETS"
DNS_TIMEOUT_ENV = "MCP_DNS_TIMEOUT_SECONDS"
DEFAULT_DNS_TIMEOUT = 3.0

_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
})
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_MAX_HOSTNAME_LENGTH = 253

# 云元数据固定地址；任何白名单都不能放行。
_METADATA_IPS = frozenset({
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("169.254.170.2"),
    ipaddress.ip_address("fd00:ec2::254"),
})
# RFC 6052 NAT64 前缀；嵌入的 IPv4 也必须过同一套检查。
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")


@dataclass(frozen=True)
class PrivateTarget:
    """一个精确放行的私有目标（协议 + 主机 + 端口）。"""

    scheme: str
    host: str
    port: int


@dataclass(frozen=True)
class TargetCheck:
    """一次目标检查的结果。

    reason=None 表示通过；addresses 是**唯一允许连接**的 IP 列表。
    """

    reason: str | None
    host: str = ""
    port: int = 0
    scheme: str = ""
    addresses: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.reason is None


def _is_metadata_host(host: str) -> bool:
    lowered = host.strip().lower().rstrip(".")
    return lowered in _BLOCKED_HOSTNAMES


def _nat64_embedded_ipv4(ip: ipaddress._BaseAddress) -> str | None:
    """提取 NAT64 前缀中嵌入的 IPv4；无法可靠提取时返回 None。"""
    if not isinstance(ip, ipaddress.IPv6Address):
        return None
    packed = ip.packed
    if ip in _NAT64_WELL_KNOWN:
        return str(ipaddress.IPv4Address(packed[12:16]))
    if ip in _NAT64_LOCAL_USE:
        # RFC 6052 /48：IPv4 位于字节 8..12，后 4 字节必须为 0
        if any(packed[12:16]):
            return None
        return str(ipaddress.IPv4Address(packed[8:12]))
    return None


def _is_nat64_address(ip: ipaddress._BaseAddress) -> bool:
    return isinstance(ip, ipaddress.IPv6Address) and (
        ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL_USE
    )


def _is_metadata_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip in _METADATA_IPS:
        return True
    embedded = _nat64_embedded_ipv4(ip)
    return embedded is not None and _is_metadata_ip(embedded)


def _blocked_ip(address: str) -> bool:
    """IP 是否属于默认禁止访问的范围。"""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True  # 无法识别的写法一律 fail closed

    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True

    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and _blocked_ip(str(mapped)):
        return True

    # NAT64：嵌入的 IPv4 也按同一套规则判定；无法提取则拒绝
    if _is_nat64_address(ip):
        embedded = _nat64_embedded_ipv4(ip)
        if embedded is None or _blocked_ip(embedded):
            return True

    return False


def _dns_timeout() -> float:
    raw = (os.getenv(DNS_TIMEOUT_ENV) or "").strip()
    if not raw:
        return DEFAULT_DNS_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        logger.warning("MCP DNS 超时配置非法，使用默认值")
        return DEFAULT_DNS_TIMEOUT
    return value if 0.05 <= value <= 30.0 else DEFAULT_DNS_TIMEOUT


def parse_private_targets(raw: str | None) -> frozenset[PrivateTarget]:
    """严格解析精确私有目标白名单；任何非法项导致全部拒绝。

    格式：`http://host:port,https://host:port`
    必须显式写端口；不允许通配符、userinfo、query/fragment。
    """
    if raw is None or not raw.strip():
        return frozenset()

    result: set[PrivateTarget] = set()
    for token in raw.split(","):
        item = token.strip()
        try:
            parts = urlsplit(item)
            scheme = parts.scheme.lower()
            if scheme not in {"http", "https"}:
                raise ValueError("scheme")
            if parts.username is not None or parts.password is not None:
                raise ValueError("userinfo")
            host = (parts.hostname or "").strip().lower().rstrip(".")
            if not host or len(host) > _MAX_HOSTNAME_LENGTH:
                raise ValueError("host")
            if parts.port is None:  # 🔴 必须显式写端口
                raise ValueError("port")
            if parts.query or parts.fragment or parts.path not in ("", "/"):
                raise ValueError("path")
            if _is_metadata_host(host) or _is_metadata_ip(host):
                raise ValueError("metadata")
        except (ValueError, UnicodeError):
            logger.warning("MCP 私有目标白名单存在非法项，已拒绝全部管理目标")
            return frozenset()

        result.add(PrivateTarget(scheme=scheme, host=host, port=parts.port))

    return frozenset(result)


def _parse_target(url: str) -> tuple[str, str, int]:
    parts = urlsplit((url or "").strip())
    if parts.scheme.lower() not in {"http", "https"}:
        raise ValueError("只允许 http / https 协议")
    host = (parts.hostname or "").strip()
    if not host or len(host) > _MAX_HOSTNAME_LENGTH:
        raise ValueError("URL 缺少主机名或主机名过长")
    if parts.username is not None or parts.password is not None:
        raise ValueError("URL 不能包含用户名或密码")
    port = parts.port
    if port is None:
        port = 443 if parts.scheme.lower() == "https" else 80
    return parts.scheme.lower(), host, port


async def check_target(url: str) -> TargetCheck:
    """完整校验目标并返回可连接的 IP 列表（供 DNS pinning 使用）。"""
    try:
        scheme, host, port = _parse_target(url)
    except ValueError as exc:
        return TargetCheck(reason=str(exc))

    normalized_host = host.lower().rstrip(".")
    allowed_private = PrivateTarget(
        scheme=scheme, host=normalized_host, port=port
    ) in parse_private_targets(os.getenv(ALLOWED_PRIVATE_TARGETS_ENV))

    # 元数据域名/地址：即使精确列入白名单也拒绝
    if _is_metadata_host(normalized_host) or _is_metadata_ip(normalized_host):
        return TargetCheck(
            reason=f"不允许访问云元数据地址：{host}",
            host=host, port=port, scheme=scheme,
        )

    # IP 字面量：不需要 DNS，直接把该 IP 作为 pinning 结果
    try:
        ipaddress.ip_address(normalized_host)
        kind = "ip"
    except ValueError:
        kind = "name"

    if kind == "ip":
        if _blocked_ip(normalized_host) and not allowed_private:
            return TargetCheck(
                reason=f"不允许访问本机/内网地址：{host}",
                host=host, port=port, scheme=scheme,
            )
        return TargetCheck(
            reason=None, host=host, port=port, scheme=scheme,
            addresses=(normalized_host,),
        )

    # 普通主机名；内部后缀仅在精确白名单下放行
    if any(normalized_host.endswith(suffix) for suffix in _BLOCKED_SUFFIXES) and not allowed_private:
        return TargetCheck(
            reason=f"不允许访问本机/内网地址：{host}",
            host=host, port=port, scheme=scheme,
        )

    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(
                socket.getaddrinfo, host, port, type=socket.SOCK_STREAM
            ),
            timeout=_dns_timeout(),
        )
    except asyncio.TimeoutError:
        return TargetCheck(
            reason=f"DNS 解析超时：{host}", host=host, port=port, scheme=scheme,
        )
    except (OSError, UnicodeError):
        return TargetCheck(
            reason=f"无法解析主机名：{host}", host=host, port=port, scheme=scheme,
        )

    # 去重且保序；每个地址都必须通过校验（不允许"忽略危险地址"）
    addresses: list[str] = []
    for info in infos:
        if not info[4]:
            continue
        address = info[4][0]
        if address in addresses:
            continue
        if _is_metadata_ip(address):
            return TargetCheck(
                reason=f"不允许访问云元数据地址：{host} -> {address}",
                host=host, port=port, scheme=scheme,
            )
        if _blocked_ip(address) and not allowed_private:
            return TargetCheck(
                reason=f"不允许访问本机/内网地址：{host} -> {address}",
                host=host, port=port, scheme=scheme,
            )
        addresses.append(address)

    if not addresses:
        return TargetCheck(
            reason=f"无法解析主机名：{host}", host=host, port=port, scheme=scheme,
        )

    # 🔴 这些地址就是后续唯一允许连接的地址（DNS pinning）
    return TargetCheck(
        reason=None, host=host, port=port, scheme=scheme,
        addresses=tuple(addresses),
    )


async def check_url_target(url: str) -> str | None:
    """兼容原有调用方：只返回可展示的拒绝原因，None 表示通过。"""
    result = await check_target(url)
    return result.reason
