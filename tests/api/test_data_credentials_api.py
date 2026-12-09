"""数据源凭据端点:网页保存/清除、脱敏视图、环境变量来源提示。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from aquant.api.main import app
from aquant.config import data_settings as ds
from aquant.config.envfile import EXTRA_KEYS


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv(ds.ENV_SETTINGS_PATH, str(tmp_path / "data_settings.json"))
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    with TestClient(app) as c:
        yield c


def _no_plaintext(body: dict) -> None:
    assert "ts-secret-123456" not in str(body)
    assert "fred-secret-abcdef" not in str(body)


def test_envfile_whitelists_vendor_credentials():
    assert {"TUSHARE_TOKEN", "FRED_API_KEY"} <= EXTRA_KEYS


def test_get_is_masked_and_reports_env(client):
    body = client.get("/api/settings/data-credentials").json()
    assert body["has_tushare_token"] is False
    assert body["has_fred_api_key"] is False
    assert body["env_configured"] == {"tushare_token": False, "fred_api_key": False}


def test_save_keeps_omitted_fields_and_accepts_clear(client, monkeypatch):
    saved = client.put("/api/settings/data-credentials", json={
        "tushare_token": "ts-secret-123456", "fred_api_key": "fred-secret-abcdef",
    }).json()
    assert saved["has_tushare_token"] is True
    assert saved["tushare_token_hint"] == "ts-s••••3456"
    _no_plaintext(saved)

    # 省略字段沿用已保存值;空串清除
    kept = client.put("/api/settings/data-credentials", json={"tushare_token": ""}).json()
    assert kept["has_tushare_token"] is False
    assert kept["has_fred_api_key"] is True
    assert kept["fred_api_key_hint"] == "fred••••cdef"
    _no_plaintext(kept)

    cleared = client.delete("/api/settings/data-credentials").json()
    assert cleared["has_fred_api_key"] is False


def test_resolve_credentials_reads_saved_values(client):
    client.put("/api/settings/data-credentials", json={"tushare_token": "web-ts-token"})
    assert ds.resolve_credentials().tushare_token == "web-ts-token"


def test_registry_injects_saved_credentials(client, monkeypatch):
    """make_source 构造 Tushare/Fred 时自动补入网页保存的凭据。"""
    from aquant.data import sources

    client.put("/api/settings/data-credentials", json={
        "tushare_token": "web-ts-token", "fred_api_key": "web-fred-key",
    })
    captured: dict = {}

    def fake_tushare(**kwargs):
        captured.update(kwargs)
        return object()

    def fake_fred(**kwargs):
        captured.update(kwargs)
        return object()

    original = {name: sources._REGISTRY[name] for name in ("tushare", "fred")}
    try:
        sources.register_source("tushare", fake_tushare)
        sources.register_source("fred", fake_fred)
        sources.make_source("tushare", codes=["000001"])
        assert captured["token"] == "web-ts-token"
        sources.make_source("fred")
        assert captured["api_key"] == "web-fred-key"
    finally:
        sources._REGISTRY.update(original)
