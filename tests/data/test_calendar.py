"""交易日历:边界显式报错、TTL 缓存、bundle 加载(移植自 mootdxPlus)。"""

from __future__ import annotations

import pandas as pd
import pytest

from aquant.data.calendar import TradingCalendar


@pytest.fixture()
def calendar():
    return TradingCalendar(days=[
        "2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08",
    ], ttl=None)


def test_normalizes_dedups_and_sorts():
    c = TradingCalendar(days=["2024-01-03", "2024-01-02", "2024-01-03", None])
    assert [str(d) for d in c.days()["date"]] == ["2024-01-02", "2024-01-03"]


def test_trading_days_and_membership(calendar):
    assert len(calendar.trading_days("2024-01-02", "2024-01-04")) == 3
    assert calendar.is_trading_day("2024-01-06") is False
    assert calendar.is_trading_day("2024-01-08") is True


def test_previous_next_boundaries_raise(calendar):
    assert str(calendar.previous_trading_day("2024-01-05")) == "2024-01-04"
    assert str(calendar.previous_trading_day("2024-01-04", include_current=True)) == "2024-01-04"
    assert str(calendar.next_trading_day("2024-01-05")) == "2024-01-08"
    with pytest.raises(ValueError):
        calendar.previous_trading_day("2024-01-01")
    with pytest.raises(ValueError):
        calendar.next_trading_day("2024-01-09")


def test_loader_called_once_and_cached():
    calls = []

    def loader():
        calls.append(1)
        return pd.DataFrame({"date": ["2024-01-02", "2024-01-03"]})

    c = TradingCalendar(loader=loader, ttl=None)
    c.days(); c.days()
    assert len(calls) == 1


def test_from_bundle(synthetic_bundle):
    c = TradingCalendar.from_bundle(synthetic_bundle, ttl=None)
    assert c.is_trading_day("2022-01-04") is True
    assert c.latest() >= pd.Timestamp("2024-12-01").date()


def test_mutually_exclusive_args():
    with pytest.raises(ValueError):
        TradingCalendar(days=["2024-01-02"], loader=lambda: pd.DataFrame())
