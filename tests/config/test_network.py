"""局域网绑定安全:非本机地址必须有 token,启动前检查给出明确中文拒绝。"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from aquant.config.network import launch_urls, validate_bind


class TestValidateBind:
    def test_loopback_needs_no_token(self):
        assert validate_bind("127.0.0.1", token_configured=False) == "127.0.0.1"
        assert validate_bind("localhost", token_configured=False) == "localhost"

    def test_lan_requires_token(self):
        with pytest.raises(ValueError, match="令牌"):
            validate_bind("0.0.0.0", token_configured=False)
        assert validate_bind("0.0.0.0", token_configured=True) == "0.0.0.0"
        assert validate_bind("192.168.1.10", token_configured=True) == "192.168.1.10"

    def test_empty_host_rejected(self):
        with pytest.raises(ValueError, match="不能为空"):
            validate_bind("  ", token_configured=True)


class TestLaunchUrls:
    def test_loopback_and_explicit_host(self):
        assert launch_urls("127.0.0.1", 8000) == ["http://127.0.0.1:8000"]
        assert launch_urls("192.168.1.10", 9000) == ["http://192.168.1.10:9000"]

    def test_any_address_uses_discovered_ips(self, monkeypatch):
        import aquant.config.network as network

        monkeypatch.setattr(network, "_private_ipv4s", lambda: ["192.168.1.7"])
        assert launch_urls("0.0.0.0", 8000) == ["http://192.168.1.7:8000"]


class TestNetworkCli:
    def _run(self, host: str, token: str | None):
        env = dict(os.environ)
        env.pop("AQUANT_MCP_TOKEN", None)
        env.pop("AQUANT_MCP_TOKENS", None)
        if token:
            env["AQUANT_MCP_TOKEN"] = token
        return subprocess.run(
            [sys.executable, "-m", "aquant.config.network_cli", host, "8123"],
            capture_output=True, text=True, env=env, timeout=30,
        )

    def test_rejects_lan_without_token(self):
        proc = self._run("0.0.0.0", None)
        assert proc.returncode == 1
        assert "令牌" in proc.stderr

    def test_allows_loopback_and_lan_with_token(self):
        local = self._run("127.0.0.1", None)
        assert local.returncode == 0 and "127.0.0.1:8123" in local.stdout
        lan = self._run("0.0.0.0", "tk_test")
        assert lan.returncode == 0
        assert "8123" in lan.stdout and "?token=" in lan.stdout
