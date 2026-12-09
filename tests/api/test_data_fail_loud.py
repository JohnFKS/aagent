"""数据获取失败必须拒绝回测:不得静默使用数据池旧数据。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from stubs import GOOD_CODE


def _bundle_stub(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "instruments.pk").write_bytes(b"")
    (bundle / "trading_dates.npy").write_bytes(b"")
    return bundle


def test_strict_coverage_raises_on_source_failure(monkeypatch, tmp_path):
    """自动补齐失败时 strict 模式抛 DataUnavailableError,不再返回 None。"""
    from aquant.data import extend

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "trading_dates.npy").write_bytes(b"")
    (bundle / "instruments.pk").write_bytes(b"")
    (bundle / "bundle_meta.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(extend, "bundle_calendar", lambda _: ("2023-01-03", "2023-03-31"))
    monkeypatch.setattr(extend, "load_instruments", lambda _: {})
    monkeypatch.setattr(extend, "auto_extend_enabled", lambda: True)

    def _boom(*args, **kwargs):
        raise extend.DataUnavailableError("行情源不可用:Baostock 限流")

    monkeypatch.setattr(extend, "_FileLock", lambda *a, **k: _NullLock())

    class _NullLock:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(extend, "_rebuild_for_coverage", _boom)
    with pytest.raises(extend.DataUnavailableError, match="行情源不可用"):
        extend.ensure_coverage(bundle, "2023-04-01", "2023-06-30", strict=True)


def test_run_backtest_refuses_range_beyond_data(synthetic_bundle, monkeypatch):
    """请求结束日超出 bundle 且未拉到数据 → 直接拒绝,不按裁剪后的区间出结果。"""
    from aquant.data.extend import DataUnavailableError
    from aquant.runner.backtest import run_backtest

    monkeypatch.delenv("AQUANT_ALLOW_SYNTHETIC_BACKTEST", raising=False)
    monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(synthetic_bundle))
    with pytest.raises(DataUnavailableError) as exc:
        run_backtest(GOOD_CODE, "2022-01-04", "2026-12-31")
    assert "数据" in str(exc.value)


def test_adapter_does_not_run_backtest_on_data_failure(monkeypatch, tmp_path):
    bundle = _bundle_stub(tmp_path)
    from aquant.api.adapter import RealRunnerAdapter
    from aquant.data import extend
    from aquant.runner import backtest as rb

    called = []

    class _FakeProc:
        returncode = 0
        def poll(self): return 0
        def wait(self, timeout=None): return 0
        def terminate(self): pass
        def kill(self): pass

    def _boom(*args, **kwargs):
        raise extend.DataUnavailableError("无法获取 000001.XSHE 的行情")

    monkeypatch.setattr(extend, "ensure_coverage", _boom)
    monkeypatch.setattr(rb.subprocess, "Popen", lambda *a, **k: _FakeProc())
    monkeypatch.setenv("AQUANT_SKIP_DATA_QUALITY", "1")
    real_run = rb.run_backtest
    def _tracked(*a, **k):
        called.append(1)
        return real_run(*a, **k)
    monkeypatch.setattr(rb, "run_backtest", _tracked)
    out = RealRunnerAdapter().run(GOOD_CODE, "2023-01-03", "2023-02-01",
                                  bundle_path=str(bundle))
    # 进入过 run_backtest,但数据闸门在启动子进程之前就拒绝(没有真正跑 worker)
    assert len(called) == 1
    assert "无法获取" in out["data_error"]


def test_fetch_reports_oids_that_were_not_obtained(synthetic_bundle, monkeypatch):
    from aquant.api.main import app
    from aquant.api import data_admin

    monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(synthetic_bundle))
    monkeypatch.setattr(data_admin, "ensure_coverage",
                        lambda *a, **k: None, raising=False)
    monkeypatch.setattr(data_admin, "default_bundle_path", lambda: synthetic_bundle)
    with TestClient(app) as client:
        resp = client.post("/api/data/fetch", json={"oids": ["999999.XSHE"]})
    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    assert "999999.XSHE" in resp.json()["error"]
