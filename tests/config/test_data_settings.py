"""数据源凭据设置:0600 落盘、逐字段优先级、脱敏视图。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aquant.config import data_settings as ds


@pytest.fixture()
def clean(tmp_path, monkeypatch):
    monkeypatch.setenv(ds.ENV_SETTINGS_PATH, str(tmp_path / "data_settings.json"))
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    return tmp_path


def test_load_missing_is_empty(clean):
    assert ds.load_settings() == ds.DEFAULTS
    assert ds.settings_path() == clean / "data_settings.json"


def test_save_writes_owner_only_and_drops_unknown_keys(clean):
    saved = ds.save_settings({
        "tushare_token": "  ts1234567890  ", "fred_api_key": "abcd1234efgh", "extra": "ignore me"
    })
    assert saved["tushare_token"] == "ts1234567890"
    assert "extra" not in saved
    path = ds.settings_path()
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert ds.load_settings()["fred_api_key"] == "abcd1234efgh"


def test_redact_never_returns_plaintext(clean):
    view = ds.redact({
        "tushare_token": "ts1234567890", "fred_api_key": "abcd1234efgh",
    })
    assert "tushare_token" not in view or view["tushare_token"] == ""
    assert "fred_api_key" not in view or view["fred_api_key"] == ""
    assert view["has_tushare_token"] is True
    assert view["tushare_token_hint"] == "ts12••••7890"
    assert view["fred_api_key_hint"] == "abcd••••efgh"
    assert view["env_configured"] == {"tushare_token": False, "fred_api_key": False}


def test_redact_reports_env_presence(clean, monkeypatch):
    monkeypatch.setenv("TUSHARE_TOKEN", "from-env")
    view = ds.redact(ds.DEFAULTS)
    assert view["has_tushare_token"] is False
    assert view["env_configured"]["tushare_token"] is True


def test_resolve_precedence_saved_then_env(clean, monkeypatch):
    monkeypatch.setenv("TUSHARE_TOKEN", "env-token")
    monkeypatch.setenv("FRED_API_KEY", "env-key")
    creds = ds.resolve_credentials()
    assert creds.tushare_token == "env-token"
    assert creds.fred_api_key == "env-key"

    ds.save_settings({"tushare_token": "web-token", "fred_api_key": ""})
    creds = ds.resolve_credentials()
    assert creds.tushare_token == "web-token"  # 网页设置优先
    assert creds.fred_api_key == "env-key"      # 空字段回退环境变量


def test_clear_settings(clean):
    ds.save_settings({"tushare_token": "ts1234567890"})
    assert ds.settings_path().exists()
    ds.clear_settings()
    assert not ds.settings_path().exists()
    assert ds.resolve_credentials() == ds.DataCredentials()
