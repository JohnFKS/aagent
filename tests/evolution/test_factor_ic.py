"""因子 IC 口径闭式测试:手算相关系数、秩相关、胜率与衰减。"""
from __future__ import annotations

import pytest

from aquant.evolution.factor_ic import (
    FactorObservation, cross_sectional_ic, evaluate_factor, pearson, rank_values,
)


def test_pearson_hand_calculated():
    assert pearson([1, 2, 3], [2, 4, 6]) == pytest.approx(1.0)
    assert pearson([1, 2, 3], [6, 4, 2]) == pytest.approx(-1.0)
    assert pearson([1, 1, 1], [1, 2, 3]) is None
    assert pearson([1, 2], [1, 2]) is None


def test_rank_values_average_ties():
    assert rank_values([10, 20, 20, 30]) == [1.0, 2.5, 2.5, 4.0]


def test_cross_sectional_ic_rank_vs_pearson():
    values = [1, 2, 3, 4]
    returns = [10, 20, 30, 40]
    assert cross_sectional_ic(values, returns) == pytest.approx(1.0)
    assert cross_sectional_ic(values, returns, rank=True) == pytest.approx(1.0)
    # 单调非线性:秩相关仍为 1,Pearson 不是
    nonlinear = [1, 4, 9, 16]
    assert cross_sectional_ic(values, nonlinear, rank=True) == pytest.approx(1.0)
    assert cross_sectional_ic(values, nonlinear) < 1.0


def _observations(slope: float, lag_slope: float = 0.0) -> list[FactorObservation]:
    rows: list[FactorObservation] = []
    for day in range(1, 9):
        for i in range(4):
            value = float(i + 1)
            rows.append(FactorObservation(
                date=f"2024-01-{day:02d}", oid=f"s{i}", value=value,
                forward_return=slope * value / 100.0,
                value_lag1=lag_slope * value,
            ))
    return rows


def test_evaluate_factor_reports_status_and_coverage():
    report = evaluate_factor("strong", _observations(slope=1.0))
    assert report.ic == pytest.approx(1.0)
    assert report.rank_ic == pytest.approx(1.0)
    assert report.positive_rate == pytest.approx(1.0)
    assert report.coverage == pytest.approx(1.0)
    assert report.status == "有效"


def test_evaluate_factor_marks_negative_ic_as_rejected():
    report = evaluate_factor("bad", _observations(slope=-1.0))
    assert report.ic == pytest.approx(-1.0)
    assert report.status == "失效"


def test_evaluate_factor_decay_ratio():
    # lag1 取 [1,2,4,3] 时对 [1,2,3,4] 的 Pearson 为 0.8(手算),
    # 当前 IC 为 1.0,故衰减比 = 0.8。
    rows: list[FactorObservation] = []
    lag_pattern = [1.0, 2.0, 4.0, 3.0]
    for day in range(1, 9):
        for i in range(4):
            rows.append(FactorObservation(
                date=f"2024-01-{day:02d}", oid=f"s{i}",
                value=float(i + 1), forward_return=float(i + 1) / 100.0,
                value_lag1=lag_pattern[i],
            ))
    report = evaluate_factor("decay", rows)
    assert report.ic_lag1 == pytest.approx(0.8)
    assert report.decay == pytest.approx(0.8)


def test_evaluate_factor_insufficient_samples_stays_in_observe():
    rows = [FactorObservation("2024-01-01", "a", 1.0, 0.01)]
    report = evaluate_factor("thin", rows)
    assert report.status == "观察"
    assert report.notes
