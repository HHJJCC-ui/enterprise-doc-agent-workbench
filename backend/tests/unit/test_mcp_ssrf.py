"""SSRF / DNS pinning 目标校验测试。

🔴 不访问真实公网、内网或云元数据地址：
   IP 判定用真实 `ipaddress`，DNS 分支只替换 `getaddrinfo` 返回值，
   但 `check_target()` 的完整逻辑（含白名单、NAT64、超时）真实执行。
"""

from __future__ import annotations

import asyncio
import ipaddress
import time

import pytest

from app.mcp import ssrf
from app.mcp.ssrf import (
    ALLOWED_PRIVATE_TARGETS_ENV,
    DNS_TIMEOUT_ENV,
    check_target,
    check_url_target,
    parse_private_targets,
)


def _check(url: str) -> str | None:
    return asyncio.run(check_url_target(url))


def _result(url: str):
    return asyncio.run(check_target(url))


@pytest.fixture(autouse=True)
def _deny_private(monkeypatch):
    monkeypatch.delenv(ALLOWED_PRIVATE_TARGETS_ENV, raising=False)
    monkeypatch.delenv(DNS_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv("MCP_ALLOW_PRIVATE_URLS", raising=False)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/mcp",
    "http://localhost:9000/mcp",
    "http://10.0.0.5/mcp",
    "http://192.168.1.10:8080/mcp",
    "http://172.16.0.9/mcp",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/mcp",
    "http://[fd00::1]/mcp",
    "http://[fe80::1]/mcp",
    "http://[::ffff:127.0.0.1]/mcp",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://foo.local/mcp",
    "http://foo.internal/mcp",
])
def test_private_metadata_and_ipv6_targets_are_blocked(url):
    reason = _check(url)
    assert reason, f"{url} 应该被拒绝"
    assert "不允许访问" in reason


def _nat64_url(ipv4: str, *, local_use: bool = False) -> str:
    if local_use:
        packed = ipaddress.IPv6Address("64:ff9b:1::").packed
        packed = packed[:8] + ipaddress.IPv4Address(ipv4).packed + bytes(4)
    else:
        packed = ipaddress.IPv6Address("64:ff9b::").packed
        packed = packed[:12] + ipaddress.IPv4Address(ipv4).packed
    return f"http://[{ipaddress.IPv6Address(packed)}]/mcp"


@pytest.mark.parametrize("ipv4, local_use", [
    ("10.0.0.1", False),
    ("192.168.1.1", False),
    ("169.254.169.254", False),
    ("10.0.0.1", True),
    ("169.254.169.254", True),
])
def test_nat64_embedded_private_or_metadata_ipv4_is_blocked(ipv4, local_use):
    reason = _check(_nat64_url(ipv4, local_use=local_use))
    assert reason
    assert "不允许访问" in reason


@pytest.mark.parametrize("url", [
    "ftp://example.com/mcp",
    "file:///etc/passwd",
    "https://user:pass@example.com/mcp",
    "http:///mcp",
    "http://example.com:notaport/mcp",
])
def test_invalid_scheme_userinfo_or_port_is_rejected(url):
    assert _check(url)


def test_public_ip_is_allowed_and_pinned():
    result = _result("https://93.184.216.34/mcp")
    assert result.ok
    assert result.addresses == ("93.184.216.34",)


def test_old_broad_switch_no_longer_bypasses_ssrf(monkeypatch):
    monkeypatch.setenv("MCP_ALLOW_PRIVATE_URLS", "1")
    assert _check("http://127.0.0.1:8000/mcp")
    assert _check("http://169.254.169.254/latest/meta-data/")


# --------------------------------------------------------------------------
# 精确私有目标白名单
# --------------------------------------------------------------------------

def test_precise_whitelist_allows_only_exact_scheme_host_port(monkeypatch):
    monkeypatch.setenv(
        ALLOWED_PRIVATE_TARGETS_ENV, "http://127.0.0.1:8000")
    assert _check("http://127.0.0.1:8000/mcp") is None
    assert _check("http://127.0.0.1:8001/mcp")          # 端口不符
    assert _check("https://127.0.0.1:8000/mcp")         # 协议不符
    assert _check("http://10.0.0.5:8000/mcp")           # 主机不符


@pytest.mark.parametrize("raw", [
    "http://127.0.0.1:8000,ftp://x:21",
    "http://127.0.0.1",                 # 缺端口
    "http://127.0.0.1:*",
    "http://user:pass@127.0.0.1:8000",
    "http://169.254.169.254:80",        # 元数据即使列入也拒绝
])
def test_invalid_whitelist_denies_all(monkeypatch, raw):
    monkeypatch.setenv(ALLOWED_PRIVATE_TARGETS_ENV, raw)
    assert parse_private_targets(raw) == frozenset()
    assert _check("http://127.0.0.1:8000/mcp")


def test_metadata_ip_is_never_allowed_even_when_whitelisted(monkeypatch):
    monkeypatch.setenv(
        ALLOWED_PRIVATE_TARGETS_ENV, "http://169.254.169.254:80")
    reason = _check("http://169.254.169.254:80/latest/meta-data/")
    assert reason and "元数据" in reason


# --------------------------------------------------------------------------
# DNS 分支：多结果、失败、超时
# --------------------------------------------------------------------------

def test_all_safe_dns_answers_are_pinned(monkeypatch):
    def fake(host, port, **kwargs):
        return [
            (2, 1, 6, "", ("93.184.216.34", 443)),
            (2, 1, 6, "", ("93.184.216.35", 443)),
        ]

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", fake)
    result = _result("https://safe.example.com/mcp")
    assert result.ok
    assert result.addresses == ("93.184.216.34", "93.184.216.35")


def test_hostname_resolving_to_private_ip_is_blocked(monkeypatch):
    def fake(host, port, **kwargs):
        return [(2, 1, 6, "", ("10.1.2.3", 443))]

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", fake)
    reason = _check("https://rebind.example.com/mcp")
    assert reason and "10.1.2.3" in reason


def test_mixed_public_and_private_answers_are_blocked(monkeypatch):
    def fake(host, port, **kwargs):
        return [
            (2, 1, 6, "", ("93.184.216.34", 443)),
            (2, 1, 6, "", ("192.168.0.2", 443)),
        ]

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", fake)
    assert _check("https://mixed.example.com/mcp")


def test_whitelisted_hostname_still_rejects_metadata_dns_answer(monkeypatch):
    monkeypatch.setenv(
        ALLOWED_PRIVATE_TARGETS_ENV, "http://internal.example.com:8080")

    def fake(host, port, **kwargs):
        return [(2, 1, 6, "", ("169.254.169.254", 8080))]

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", fake)
    reason = _check("http://internal.example.com:8080/mcp")
    assert reason and "元数据" in reason


def test_unresolvable_hostname_is_reported(monkeypatch):
    def boom(host, port, **kwargs):
        raise OSError("name or service not known")

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", boom)
    reason = _check("https://no-such-host.invalid/mcp")
    assert reason and "无法解析" in reason


def test_dns_timeout_is_enforced(monkeypatch):
    monkeypatch.setenv(DNS_TIMEOUT_ENV, "0.05")

    def slow(host, port, **kwargs):
        time.sleep(0.3)
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", slow)
    reason = _check("https://slow.example.com/mcp")
    assert reason and "DNS 解析超时" in reason
