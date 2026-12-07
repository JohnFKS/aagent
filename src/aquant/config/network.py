"""启动绑定地址的安全约束。

默认只监听 127.0.0.1;绑定 0.0.0.0(局域网/公网)时必须配置 token 闸门,
否则启动脚本会直接拒绝——平台含 LLM 密钥设置、本地数据管理与回测写端点,
无鉴权对外暴露属于安全事故,不能作为"方便访问"的默认行为。
"""
from __future__ import annotations

import socket
from typing import Iterable

__all__ = ["LOOPBACK_HOSTS", "validate_bind", "launch_urls"]

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "127.0.0.1"})


def validate_bind(host: str, *, token_configured: bool) -> str:
    """校验绑定地址;非 loopback 且无 token 时抛 ValueError。"""
    value = (host or "").strip()
    if not value:
        raise ValueError("绑定地址不能为空")
    if value in LOOPBACK_HOSTS:
        return value
    if not token_configured:
        raise ValueError(
            "绑定非本机地址需要访问令牌:先设置 AQUANT_MCP_TOKEN 或 AQUANT_MCP_TOKENS "
            "再启动(可写进 .env)。未配置令牌时平台只允许 127.0.0.1 访问。"
        )
    return value


def _private_ipv4s() -> list[str]:
    found: set[str] = set()
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return []
    for info in infos:
        ip = info[4][0]
        if ip.startswith("127.") or ip == "0.0.0.0":
            continue
        found.add(ip)
    return sorted(found)


def launch_urls(host: str, port: int | str) -> list[str]:
    """给出可直接复制到其它设备的访问地址(含 token 提示由调用方负责)。"""
    if host in LOOPBACK_HOSTS:
        return [f"http://127.0.0.1:{port}"]
    urls = [f"http://{host}:{port}"]
    if host == "0.0.0.0":
        urls = [f"http://{ip}:{port}" for ip in _private_ipv4s()] or urls
    return urls


def first_present(values: Iterable[str | None]) -> bool:
    return any(bool(v and v.strip()) for v in values)
