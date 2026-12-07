"""技术因子:手算口径 + 历史不足容错 + PIT 截断回归。"""

from __future__ import annotations

import math

import pytest

from aquant.factors.base import FactorInput
from aquant.factors.technical import (
    MACDFactor, MAFactor, RSIFactor, RelativeStrengthFactor,
    VolatilityFactor, VolumeRatioFactor, ema,
)


class TestEMA:
    def test_alpha_half_sequence(self):
        assert ema([1, 2, 3, 4, 5], 3) == pytest.approx([1, 1.5, 2.25, 3.125, 4.0625])


class TestMAFactor:
    def test_value_and_insufficient_history(self):
        assert MAFactor(3)(FactorInput(close=[10, 11, 12, 13, 14])) == pytest.approx(13)
        assert MAFactor(3)(FactorInput(close=[10, 11])) is None

    def test_ignores_non_finite_values(self):
        assert MAFactor(2)(FactorInput(close=[10, float("nan"), 12])) == pytest.approx(11)


class TestMACDFactor:
    def test_hand_calculated_histogram(self):
        # DIF=[0,.2667,.5156,.6945,.8118], DEA=[0,.1778,.4030,.5973,.7403]
        f = MACDFactor(2, 4, 2)
        assert f.lookback == 4
        assert f(FactorInput(close=[1, 2, 3, 4, 5])) == pytest.approx(0.0714798354, abs=1e-8)
        assert f(FactorInput(close=[1, 2, 3])) is None
        assert MACDFactor(4, 4, 2)(FactorInput(close=[1] * 20)) is None


class TestRSIFactor:
    def test_wilder_reference_series(self):
        closes = [
            44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84,
            46.08, 45.89, 46.03, 45.61, 46.28, 46.28,
        ]
        assert RSIFactor(14)(FactorInput(close=closes)) == pytest.approx(70.46, abs=0.01)

    def test_all_up_all_down_and_insufficient(self):
        assert RSIFactor(3)(FactorInput(close=[10, 11, 12, 13])) == 100
        assert RSIFactor(3)(FactorInput(close=[13, 12, 11, 10])) == 0
        assert RSIFactor(3)(FactorInput(close=[10, 11])) is None


class TestVolatilityFactor:
    def test_population_std_of_returns(self):
        value = VolatilityFactor(4)(FactorInput(close=[10, 11, 12, 13, 14]))
        assert value == pytest.approx(0.0086134301, abs=1e-8)
        assert VolatilityFactor(4)(FactorInput(close=[10, 11, 12])) is None


class TestVolumeRatioFactor:
    def test_ratio_to_recent_mean(self):
        data = FactorInput(close=[10] * 5, volume=[100, 200, 300, 400, 500])
        assert VolumeRatioFactor(2)(data) == pytest.approx(500 / 450)
        assert VolumeRatioFactor(2)(FactorInput(close=[10, 10])) is None


class TestRelativeStrengthFactor:
    def test_excess_over_benchmark(self):
        data = FactorInput(close=[10, 11, 12], benchmark=[100, 101, 102])
        assert RelativeStrengthFactor(1)(data) == pytest.approx(12 / 11 - 102 / 101)
        assert RelativeStrengthFactor(1)(FactorInput(close=[10, 11, 12])) is None


class TestPITTruncation:
    def test_as_of_never_leaks_future_bars(self):
        full = FactorInput(
            close=[10, 11, 12, 13, 14, 9999, 9999],
            volume=[100, 200, 300, 400, 500, 1, 1],
            dates=["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
                   "2024-01-08", "2024-01-09", "2024-01-10"],
            date="2024-01-08",
        )
        truncated = full.as_of("2024-01-08")
        assert len(truncated.close) == 5
        assert MAFactor(3)(truncated) == pytest.approx(13)
        assert MAFactor(3)(full) == pytest.approx((14 + 9999 + 9999) / 3)
        assert VolumeRatioFactor(2)(truncated) == pytest.approx(500 / 450)
        # 未提供 dates 时无法截断,原样返回(调用方需自行保证口径)
        assert FactorInput(close=[1, 2]).as_of("2024-01-01").close == [1, 2]
