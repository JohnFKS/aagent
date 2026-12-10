"""数据源优先级表与 em_get 节流工具(移植自 a-stock-data)。"""

from __future__ import annotations

import pytest

from aquant.data.priority import (
    EM_MIN_INTERVAL,
    DataSourcePriority,
    select_source,
)


def test_priority_values():
    assert DataSourcePriority.TENCENT == 1
    assert DataSourcePriority.EXCHANGE == 2
    assert DataSourcePriority.ALTERNATIVE == 3
    assert DataSourcePriority.MOOTDX == 4
    assert DataSourcePriority.BAOSTOCK == 5
    assert DataSourcePriority.EASTMONEY == 5
    assert DataSourcePriority.IWENCAI == 6


def test_priority_of_known_sources():
    assert DataSourcePriority.of("tencent") == 1
    assert DataSourcePriority.of("baostock") == 5
    assert DataSourcePriority.of("eastmoney") == 5
    assert DataSourcePriority.of("mootdx") == 4


def test_priority_of_unknown_falls_back_to_eastmoney():
    assert DataSourcePriority.of("unknown-source") == DataSourcePriority.EASTMONEY


def test_priority_labels():
    assert "腾讯" in DataSourcePriority.label(1)
    assert "东财" in DataSourcePriority.label(5)
    assert DataSourcePriority.label(99) == "未知"


def test_select_source_picks_lowest_priority():
    candidates = ["eastmoney", "tencent", "baostock"]
    assert select_source(candidates) == "tencent"


def test_select_source_respects_explicit_preference():
    candidates = ["eastmoney", "tencent", "baostock"]
    assert select_source(candidates, prefer="baostock") == "baostock"


def test_select_source_unknown_preference_ignored():
    candidates = ["eastmoney", "tencent"]
    assert select_source(candidates, prefer="baostock") == "tencent"


def test_em_min_interval_default():
    assert EM_MIN_INTERVAL == 1.0
