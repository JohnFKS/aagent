"""启动前检查:python -m aquant.config.network_cli <host> <port>。

退出码 0 = 允许启动(并打印可访问地址);1 = 拒绝启动(打印中文原因)。
"""
from __future__ import annotations

import argparse
import os
import sys

from aquant.config.network import first_present, launch_urls, validate_bind


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aquant.config.network_cli")
    parser.add_argument("host")
    parser.add_argument("port", type=int)
    args = parser.parse_args(argv)
    configured = first_present((
        os.environ.get("AQUANT_MCP_TOKEN"), os.environ.get("AQUANT_MCP_TOKENS")
    ))
    try:
        host = validate_bind(args.host, token_configured=configured)
    except ValueError as exc:
        print(f"拒绝启动:{exc}", file=sys.stderr)
        return 1
    for url in launch_urls(host, args.port):
        print(f"访问地址:{url}")
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "已启用令牌闸门;局域网设备打开页面时请在地址后加 ?token=<你的令牌>"
            "(仅保存在当前标签页会话),或直接给 API 请求带 X-Mcp-Token 头。"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
