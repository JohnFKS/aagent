"""财务因子的 PIT 纪律:公告日之前绝不许看到报告期数据。"""

from __future__ import annotations

import pytest

from aquant.data.fundamentals import FinancialRecord, FinancialStore
from aquant.factors.base import FactorInput
from aquant.factors.fundamental import FinancialFieldFactor
from aquant.factors.registry import FACTOR_TYPES, FactorRegistry


@pytest.fixture()
def store(tmp_path):
    return FinancialStore(root=tmp_path / "fundamentals")


def _records():
    return [
        FinancialRecord(
            oid="000001.XSHE", report_period="2025-12-31", ann_date="2026-04-28",
            fields={"roe": 0.18, "eps": 2.1}, source="tushare",
        ),
        FinancialRecord(
            oid="000001.XSHE", report_period="2025-09-30", ann_date="2025-10-30",
            fields={"roe": 0.12, "eps": 1.4}, source="tushare",
        ),
    ]


def test_factor_is_registered():
    assert FACTOR_TYPES["financial_field"] is FinancialFieldFactor


def test_no_future_financial_data_before_announcement(store):
    store.put(_records(), source="tushare")
    factor = FinancialFieldFactor("roe", oid="000001.XSHE", store=store)
    # 报告期是 2025-12-31,但公告在 2026-04-28:1 月只能用三季报
    jan = FactorInput(close=[1.0], date="2026-01-15", oid="000001.XSHE")
    assert factor(jan) == pytest.approx(0.12)
    may = FactorInput(close=[1.0], date="2026-05-06", oid="000001.XSHE")
    assert factor(may) == pytest.approx(0.18)


def test_missing_oid_or_date_returns_none(store):
    store.put(_records(), source="tushare")
    factor = FinancialFieldFactor("roe", store=store)
    assert factor(FactorInput(close=[1.0], date="2026-05-06")) is None
    assert factor(FactorInput(close=[1.0], oid="000001.XSHE")) is None


def test_factor_works_with_in_memory_records():
    factor = FinancialFieldFactor("eps", records=_records())
    assert factor(FactorInput(close=[1.0], date="2025-11-01", oid="000001.XSHE")) == 1.4


def test_as_of_keeps_oid_for_pit_input():
    data = FactorInput(
        close=[1, 2, 3], dates=["2026-01-01", "2026-01-02", "2026-01-03"],
        date="2026-01-03", oid="600519.XSHG",
    )
    truncated = data.as_of("2026-01-02")
    assert truncated.oid == "600519.XSHG"
    assert list(truncated.close) == [1, 2]


def test_registry_can_build_pit_factor_from_config():
    registry = FactorRegistry.from_config({
        "enabled": {"roe_pit": {"type": "financial_field", "params": {
            "field": "roe", "oid": "000001.XSHE",
        }}}
    })
    assert registry.get("roe_pit") is not None
    assert registry.describe()[0]["type"] == "financial_field"
