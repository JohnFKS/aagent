"""健康检查端点测试:/api/health(公开,零环境细节)与 /api/health/data(readonly,数据就绪度)。

口径与 MCP direct 的 platform_health 共用 aquant.config.health,这里同时验证两条入口同构。
"""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from aquant import __version__
from aquant.api import token_gate
from aquant.api.main import app
from aquant.config.health import data_health, expected_last_trading_day, service_health
from aquant.mcp_server import service

PUBLIC_KEYS = {
    "status", "version", "rqalpha", "bundle_ready", "llm_configured", "llm_keyless",
    "llm_config_error", "token_gate",
}
DATA_KEYS = {
    "bundle_path", "ready", "start", "end", "trading_days", "instruments", "real_market_data",
    "auto_extend", "expected_through", "days_behind", "fresh",
}


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


class TestExpectedLastTradingDay:
    def test_weekday_before_and_after_data_ready_hour(self):
        # 周五 19:00:行情应已覆盖到当天;周五 10:00:当天数据尚未可得,以前一交易日为准
        assert expected_last_trading_day(datetime(2024, 3, 8, 19, 0)) == datetime(2024, 3, 8).date()
        assert expected_last_trading_day(datetime(2024, 3, 8, 10, 0)) == datetime(2024, 3, 7).date()

    def test_weekend_and_monday_morning_roll_back_to_friday(self):
        assert expected_last_trading_day(datetime(2024, 3, 9, 12, 0)) == datetime(2024, 3, 8).date()
        assert expected_last_trading_day(datetime(2024, 3, 10, 20, 0)) == datetime(2024, 3, 8).date()
        assert expected_last_trading_day(datetime(2024, 3, 11, 9, 0)) == datetime(2024, 3, 8).date()


class TestServiceHealth:
    def test_public_payload_has_only_booleans_and_versions(self, client, monkeypatch):
        monkeypatch.setenv("AQUANT_BUNDLE_PATH", "/secret/location/bundle-xyz")
        for name in ("AQUANT_LLM_BASE_URL", "AQUANT_LLM_MODEL", "AQUANT_LLM_API_KEY"):
            monkeypatch.setenv(name, {"AQUANT_LLM_BASE_URL": "http://private-llm.example/v1",
                                      "AQUANT_LLM_MODEL": "private-model-name", "AQUANT_LLM_API_KEY": "sk-top-secret"}[name])
        resp = client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == PUBLIC_KEYS
        assert body["status"] == "ok" and body["version"] == __version__
        assert body["llm_configured"] is True and body["llm_keyless"] is False
        assert body["bundle_ready"] is False and body["token_gate"] is False
        assert body["llm_config_error"] is None
        # 公开端点不泄露任何环境细节:路径、模型名、Base URL、密钥都不得出现
        for secret in ("/secret/location", "private-model-name", "private-llm.example", "sk-top-secret"):
            assert secret not in resp.text

    def test_keyless_and_broken_config_are_reported_without_secrets(self, client, monkeypatch, tmp_path):
        monkeypatch.setenv("AQUANT_LLM_SETTINGS_PATH", str(tmp_path / "llm_settings.json"))
        monkeypatch.setenv("AQUANT_LLM_MODEL", "only-model")
        body = service_health()
        assert body["llm_configured"] is False and body["llm_config_error"]
        assert "Base URL" in body["llm_config_error"] and "only-model" not in body["llm_config_error"]
        monkeypatch.setenv("AQUANT_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
        assert service_health()["llm_keyless"] is True

    def test_token_gate_flag(self, client, monkeypatch):
        monkeypatch.setenv("AQUANT_MCP_TOKEN", "tkn")
        try:
            assert service_health()["token_gate"] is True
            # /api/health 本身不过闸门
            assert client.get("/api/health").status_code == 200
        finally:
            monkeypatch.delenv("AQUANT_MCP_TOKEN")
            token_gate._reset_rate_limits()


class TestDataHealth:
    def test_missing_bundle(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(tmp_path / "nope"))
        data = data_health(now=datetime(2024, 6, 3, 10, 0))
        assert set(data) == DATA_KEYS
        assert data["ready"] is False and data["fresh"] is None and data["days_behind"] is None
        assert data["start"] is None and data["end"] is None and data["real_market_data"] is None
        assert data["instruments"] == 0 and data["bundle_path"].endswith("nope")

    def test_synthetic_bundle_is_ready_but_stale_and_not_real(self, synthetic_bundle_env):
        now = datetime(2026, 12, 4, 19, 0)  # 周五收盘后
        data = data_health(now=now)
        assert data["ready"] is True
        assert (data["start"], data["end"]) == ("2022-01-03", "2024-12-31")
        assert data["trading_days"] and data["trading_days"] > 600
        assert data["instruments"] == 3  # 2 只股票 + 基准指数
        assert data["real_market_data"] is False  # 合成数据没有真实构建的元数据文件
        assert data["expected_through"] == "2026-12-04"
        assert data["days_behind"] == (datetime(2026, 12, 4).date() - datetime(2024, 12, 31).date()).days
        assert data["fresh"] is False and data["auto_extend"] is True

    def test_fresh_when_bundle_reaches_expected_day(self, synthetic_bundle_env, monkeypatch):
        data = data_health(now=datetime(2024, 12, 31, 19, 0))
        assert data["days_behind"] == 0 and data["fresh"] is True
        monkeypatch.setenv("AQUANT_BUNDLE_AUTO_EXTEND", "0")
        assert data_health(now=datetime(2024, 12, 31, 19, 0))["auto_extend"] is False

    def test_health_check_never_raises_on_corrupt_bundle(self, monkeypatch, tmp_path):
        (tmp_path / "trading_dates.npy").write_bytes(b"not a numpy file")
        (tmp_path / "instruments.pk").write_bytes(b"junk")
        monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(tmp_path))
        assert data_health()["ready"] is False
        assert service_health()["status"] == "ok"


class TestHealthEndpoints:
    def test_rest_and_direct_return_the_same_shape(self, client, synthetic_bundle_env):
        rest = client.get("/api/health/data")
        assert rest.status_code == 200
        assert set(rest.json()) == DATA_KEYS
        status, direct = service.service_request("GET", "/api/health/data")
        assert status == 200 and direct == rest.json()
        public = client.get("/api/health").json()
        status, direct_public = service.service_request("GET", "/api/health")
        assert status == 200 and set(direct_public) == set(public)
        assert direct_public["bundle_ready"] is True and public["bundle_ready"] is True

    def test_data_health_is_gated_readwrite_free_but_not_public(self, client, monkeypatch):
        monkeypatch.setenv("AQUANT_MCP_TOKENS", '{"tk_ro": {"scope": "readonly"}, "tk_rw": {"scope": "readwrite"}}')
        token_gate._reset_rate_limits()
        try:
            assert client.get("/api/health/data").status_code == 401  # 闸门开启后不再公开
            assert client.get("/api/health/data", headers={"X-MCP-Token": "tk_ro"}).status_code == 200
            assert client.get("/api/health/data", headers={"X-MCP-Token": "tk_rw"}).status_code == 200
            assert client.get("/api/health", headers={"X-MCP-Token": "wrong"}).status_code == 200
        finally:
            monkeypatch.delenv("AQUANT_MCP_TOKENS")
            token_gate._reset_rate_limits()
