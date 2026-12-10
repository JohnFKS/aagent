"""数据源注册表 + cross_check CLI 的零网络测试。"""
from __future__ import annotations

import importlib
import json
import subprocess
import sys

import pandas as pd
import pytest

from aquant.data import sources
from aquant.data.cross_check import main as cross_check_main
from aquant.data.provider import DAILY_COLUMNS
from aquant.data.sources import SourceRegistryError
from aquant.data.synthetic_source import SyntheticSource

EXPECTED = {
    "tushare", "baostock", "akshare", "etf",
    "synthetic", "yfinance", "fred", "tdx",
}
IDX = pd.date_range("2024-01-02", periods=5, freq="B")


class FakeSource:
    """最小的 BarSource 替身(CLI/注册表用)。"""

    def __init__(self, scale: float = 1.0, days: int = 5, **kwargs):
        idx = IDX[:days]
        self.calls = kwargs
        self.df = pd.DataFrame({
            "open": [10.0 * scale] * len(idx),
            "high": [11.0 * scale] * len(idx),
            "low": [9.0 * scale] * len(idx),
            "close": [10.5 * scale] * len(idx),
            "volume": [1_000_000.0] * len(idx),
            "total_turnover": [1.05e7 * scale] * len(idx),
        }, index=idx)

    def daily_raw(self, oid):
        return self.df.copy()

    def adjust_factor(self, oid):
        return pd.Series(1.0, index=self.df.index)


def test_available_sources_and_metadata():
    info = sources.available_sources()
    assert set(info) == EXPECTED
    for name, meta in info.items():
        assert isinstance(meta["description"], str) and meta["description"]
        assert isinstance(meta["requires"], tuple)
    assert sources.source_requires("baostock") == ("baostock",)
    assert sources.source_requires("akshare") == ("akshare",)
    assert sources.source_requires("etf") == ("akshare",)
    assert sources.source_requires("tushare") == ()
    assert sources.source_requires("fred") == ()


def test_make_source_synthetic_is_offline_and_protocol_ready():
    src = sources.make_source("synthetic", n_instruments=2, start="2024-01-01", end="2024-04-01")
    assert isinstance(src, SyntheticSource)
    instruments = src.instruments()
    assert len(instruments) == 2
    assert all(i["round_lot"] == 100 and i["type"] == "CS" for i in instruments)
    assert list(src.daily_raw(instruments[0]["order_book_id"]).columns) == list(DAILY_COLUMNS)


def test_unknown_name_error_lists_available_names():
    with pytest.raises(SourceRegistryError) as exc:
        sources.make_source("no_such_source")
    message = str(exc.value)
    assert "no_such_source" in message and "可用数据源" in message
    for name in sorted(EXPECTED):
        assert name in message
    with pytest.raises(SourceRegistryError):
        sources.source_requires("no_such_source")


def test_missing_optional_dependency_names_pip_extra(monkeypatch):
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(module, *args, **kwargs):
        if module == "akshare":
            return None
        return real_find_spec(module, *args, **kwargs)

    monkeypatch.setattr(sources.importlib.util, "find_spec", fake_find_spec)
    with pytest.raises(SourceRegistryError, match="pip install 'aquant\\[akshare\\]'"):
        sources.make_source("akshare", codes=["000001"], start="2024-01-01", end="2024-06-01")
    # 仅查元数据不触发依赖检查
    assert sources.source_requires("baostock") == ("baostock",)


def test_register_source_override_passes_kwargs():
    seen = {}

    def factory(**kwargs):
        seen.update(kwargs)
        return FakeSource(**kwargs)

    spec = sources.register_source("unit_fake", factory, description="测试源")
    assert spec.name == "unit_fake" and sources.source_requires("unit_fake") == ()
    src = sources.make_source("unit_fake", codes=["000001.XSHE"], scale=1.5)
    assert isinstance(src, FakeSource)
    assert seen["codes"] == ["000001.XSHE"] and seen["scale"] == 1.5
    assert sources.available_sources()["unit_fake"]["description"] == "测试源"


def test_importing_registry_does_not_import_optional_deps_or_network_clients():
    code = (
        "import aquant.data.sources, sys; "
        "assert not {'akshare','baostock','httpx'} & set(sys.modules), "
        "sorted({'akshare','baostock','httpx'} & set(sys.modules))"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_construction_of_network_sources_is_lazy():
    from aquant.data.fred_source import FredSource
    from aquant.data.tushare_source import TushareSource
    from aquant.data.yfinance_source import YFinanceSource

    tushare = TushareSource(["000001"], "2024-01-01", "2024-06-01", token="x")
    yahoo = YFinanceSource(["AAPL"], "2024-01-01", "2024-06-01")
    fred = FredSource(api_key="x")
    assert all(s._client is None for s in (tushare, yahoo, fred))


# ---- cross_check CLI ------------------------------------------------------
@pytest.fixture()
def cli_sources():
    sources.register_source(
        "cli_a", lambda **kw: FakeSource(1.0, days=3, **kw), description="CLI A"
    )
    sources.register_source(
        "cli_b", lambda **kw: FakeSource(1.0, **kw), description="CLI B"
    )
    sources.register_source(
        "cli_conflict", lambda **kw: FakeSource(1.2, **kw), description="CLI 冲突"
    )


def _argv(b: str, *, as_json: bool = True) -> list[str]:
    args = [
        "--a", "cli_a", "--b", b, "--primary", "cli_a",
        "--codes", "000001.XSHE", "--start", "2024-01-01", "--end", "2024-12-31",
    ]
    return args + (["--json"] if as_json else [])


def test_cli_consistent_sources_exit_0(cli_sources, capsys):
    code = cross_check_main(_argv("cli_b"))
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["chosen"] == "cli_a" and report["conflicts"] == []


def test_cli_conflict_exit_1(cli_sources, capsys):
    code = cross_check_main(_argv("cli_conflict"))
    assert code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["used_fallback"] is True and report["conflicts"]


def test_cli_error_exit_2(cli_sources, capsys):
    assert cross_check_main(_argv("unknown_cli_source")) == 2
    assert "交叉校验失败" in capsys.readouterr().err
    bad_primary = ["--a", "cli_a", "--b", "cli_b", "--primary", "nope",
                   "--codes", "000001.XSHE", "--start", "2024-01-01", "--end", "2024-12-31"]
    assert cross_check_main(bad_primary) == 2
