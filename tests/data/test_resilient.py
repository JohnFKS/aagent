"""主力失败切备用:单方法级故障转移。"""

from __future__ import annotations

import pandas as pd
import pytest
from aquant.data.provider import BarSource
from aquant.data.resilient import ResilientSource


class _Source:
    def __init__(self, fail: set[str] | None = None, tag: str = "p") -> None:
        self.fail = fail or set()
        self.tag = tag
        self.df = pd.DataFrame(
            {"open": [1.0], "high": [1.2], "low": [0.9], "close": [1.1],
             "volume": [100.0], "total_turnover": [110.0]},
            index=pd.to_datetime(["2024-01-02"]),
        )

    def instruments(self):
        return [{"order_book_id": self.tag}]

    def daily_raw(self, oid):
        if "daily_raw" in self.fail:
            raise RuntimeError("限流")
        return self.df

    def adjust_factor(self, oid):
        return pd.Series([1.0], index=self.df.index)

    def dividends(self, oid):
        return pd.DataFrame()

    def splits(self, oid):
        return pd.DataFrame()

    def suspended_days(self, oid):
        return []

    def st_days(self, oid):
        return []


def test_healthy_primary_never_touches_backup():
    p, b = _Source(tag="p"), _Source(tag="b")
    wrapper = ResilientSource(p, b)
    assert isinstance(wrapper, BarSource)
    assert wrapper.instruments() == [{"order_book_id": "p"}]
    assert wrapper.warnings == []


def test_failed_method_falls_back_and_records_warning():
    wrapper = ResilientSource(_Source(fail={"daily_raw"}, tag="p"), _Source(tag="b"))
    got = wrapper.daily_raw("000001.XSHE")
    assert got.iloc[0]["close"] == 1.1
    assert len(wrapper.warnings) == 1
    assert "daily_raw" in wrapper.warnings[0]
    assert "备用" in wrapper.warnings[0]


def test_empty_result_is_not_treated_as_failure():
    class Empty(_Source):
        def suspended_days(self, oid):
            return []

    wrapper = ResilientSource(Empty(tag="p"), _Source(tag="b"))
    assert wrapper.suspended_days("x") == []
    assert wrapper.warnings == []


def test_close_delegates_to_both_sources():
    class Closable(_Source):
        def __init__(self):
            super().__init__()
            self.closed = False

        def close(self):
            self.closed = True

    p, b = Closable(), Closable()
    ResilientSource(p, b).close()
    assert p.closed and b.closed
