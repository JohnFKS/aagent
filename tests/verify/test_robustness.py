"""Layer 4 扩展测试:滚动窗口稳定性(walk-forward)与市场状态分段压力测试。

全部是纯函数,期望值手算复核(年化按 252 个交易日)。
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from aquant.verify import robustness as rob


def _dates(n: int, start: str = "2024-01-01") -> list[str]:
    d0 = date.fromisoformat(start)
    return [(d0 + timedelta(days=i)).isoformat() for i in range(n)]


def _series(dates: list[str], values: list[float]) -> list[dict]:
    return [{"date": d, "net_value": v} for d, v in zip(dates, values)]


def _fill(day: str, oid: str, side: str, price: float) -> dict:
    return {"datetime": day, "order_book_id": oid, "side": side, "last_price": price,
            "last_quantity": 100, "commission": 0.0, "tax": 0.0}


class TestRollingWindows:
    def test_windows_are_contiguous_full_length_with_tail(self):
        dates = _dates(12)
        windows, tail = rob.rolling_windows(dates, train_days=3, test_days=2)
        assert tail == 1  # 12 - 3 - 2×4
        assert [(w.train_start, w.train_end, w.test_start, w.test_end) for w in windows] == [
            ("2024-01-01", "2024-01-03", "2024-01-04", "2024-01-05"),
            ("2024-01-03", "2024-01-05", "2024-01-06", "2024-01-07"),
            ("2024-01-05", "2024-01-07", "2024-01-08", "2024-01-09"),
            ("2024-01-07", "2024-01-09", "2024-01-10", "2024-01-11"),
        ]
        assert [w.index for w in windows] == [1, 2, 3, 4]

    def test_exact_multiple_has_no_tail(self):
        windows, tail = rob.rolling_windows(_dates(7), train_days=3, test_days=2)
        assert tail == 0 and len(windows) == 2

    def test_too_short_range_yields_no_windows(self):
        assert rob.rolling_windows(_dates(4), train_days=3, test_days=2) == ([], 1)
        assert rob.rolling_windows([], train_days=3, test_days=2) == ([], 0)

    @pytest.mark.parametrize("kwargs", [{"train_days": 0, "test_days": 2}, {"train_days": 3, "test_days": 0}])
    def test_non_positive_sizes_rejected(self, kwargs):
        with pytest.raises(ValueError):
            rob.rolling_windows(_dates(10), **kwargs)


class TestWindowStats:
    def test_hand_computed_window(self):
        dates = _dates(6)
        values = [100, 101, 102, 100, 110, 99]
        bench = [50, 50, 50, 50, 50, 51]
        window, _ = rob.rolling_windows(dates, train_days=3, test_days=2)
        stats = rob.window_stats(dates, values, dates, bench, window[0])
        # 基准点 = 窗口开始前最后一个交易日(01-03,净值 102);窗末 01-05 净值 110
        assert stats["strategy_return"] == pytest.approx(110 / 102 - 1, abs=1e-6)
        assert stats["benchmark_return"] == 0.0 and stats["excess"] == pytest.approx(110 / 102 - 1, abs=1e-6)
        # 窗内回撤:102 → 100(01-04)后涨到 110
        assert stats["max_drawdown"] == pytest.approx(100 / 102 - 1, abs=1e-6)
        # 日收益 [-1.96%, +10%]:均值 4.02%,总体标准差 5.98% → 年化 × √252
        daily = [100 / 102 - 1, 110 / 100 - 1]
        mean = sum(daily) / 2
        std = math.sqrt(sum((d - mean) ** 2 for d in daily) / 2)
        assert stats["volatility"] == pytest.approx(std * math.sqrt(252), abs=1e-6)

    def test_trades_are_attributed_by_exit_date(self):
        dates = _dates(6)
        values = [100, 101, 102, 100, 110, 99]
        trades = [
            _fill("2024-01-01", "000001.XSHE", "BUY", 10.0), _fill("2024-01-05", "000001.XSHE", "SELL", 11.0),
            _fill("2024-01-01", "600000.XSHG", "BUY", 20.0), _fill("2024-01-02", "600000.XSHG", "SELL", 19.0),
        ]
        window, _ = rob.rolling_windows(dates, train_days=3, test_days=2)
        from aquant.verify.attribution import closed_trades

        closed = closed_trades(trades)[0]
        stats = rob.window_stats(dates, values, [], [], window[0], closed)
        assert stats["closed_trades"] == 1 and stats["trade_win_rate"] == 1.0  # 只有 01-05 平仓的那笔

    def test_missing_benchmark_or_base(self):
        dates = _dates(6)
        values = [100, 101, 102, 100, 110, 99]
        window, _ = rob.rolling_windows(dates, train_days=3, test_days=2)
        stats = rob.window_stats(dates, values, [], [], window[0])
        assert stats["benchmark_return"] is None and stats["excess"] is None
        assert stats["strategy_return"] is not None
        # 基准点净值为 0 → 无法计算
        assert rob.window_stats(dates, [100, 101, 0, 100, 110, 99], [], [], window[0]) is None

    def test_benchmark_dates_may_lead_or_lag(self):
        """基准与策略的交易日不必完全一致:按'当日或之前最近'对齐。"""
        dates = _dates(6)
        values = [100, 101, 102, 100, 110, 99]
        window, _ = rob.rolling_windows(dates, train_days=3, test_days=2)
        # 基准缺 01-03 与 01-05:基准点取 01-02 的 50,窗末取 01-04 的 55
        bench = _series(["2024-01-01", "2024-01-02", "2024-01-04"], [50, 50, 55])
        stats = rob.window_stats(dates, values, [p["date"] for p in bench], [p["net_value"] for p in bench], window[0])
        assert stats["benchmark_return"] == pytest.approx(0.10)


class TestSummarizeAndChecks:
    def _windows(self):
        return [
            {"index": 1, "test_start": "d1", "test_end": "d2", "excess": 0.05, "strategy_return": 0.06},
            {"index": 2, "test_start": "d3", "test_end": "d4", "excess": -0.02, "strategy_return": -0.01},
            {"index": 3, "test_start": "d5", "test_end": "d6", "excess": -0.01, "strategy_return": 0.0},
            {"index": 4, "test_start": "d7", "test_end": "d8", "excess": 0.10, "strategy_return": 0.12},
            {"index": 5, "test_start": "d9", "test_end": "d10", "excess": None, "strategy_return": 0.03},
        ]

    def test_summary_hand_computed(self):
        s = rob.summarize_windows(self._windows())
        assert s["win_rate"] == 0.5                 # 4 个可比较窗口中 2 个跑赢
        assert s["positive_rate"] == 0.6            # 5 个窗口中 3 个绝对收益为正
        assert s["mean_excess"] == pytest.approx(0.03)
        assert s["std_excess"] == pytest.approx(math.sqrt(0.00235), abs=1e-6)
        assert s["stability_ratio"] == pytest.approx(0.03 / math.sqrt(0.00235), abs=1e-4)
        assert s["max_losing_streak"] == 2         # 第 2、3 窗连续跑输;第 5 窗无基准也计为未跑赢
        assert s["profit_concentration"] == pytest.approx(0.12 / (0.06 + 0.12 + 0.03))
        assert s["worst"]["index"] == 2 and s["best"]["index"] == 4

    def test_empty_summary(self):
        s = rob.summarize_windows([])
        assert s["win_rate"] is None and s["max_losing_streak"] == 0 and s["worst"] is None

    def test_insufficient_when_fewer_than_three_windows(self):
        checks, status = rob.walk_forward_checks([], rob.summarize_windows([]))
        assert status == "insufficient" and [c["rule"] for c in checks] == ["window_count"]
        checks, status = rob.walk_forward_checks(self._windows()[:2], rob.summarize_windows(self._windows()[:2]))
        assert status == "insufficient"

    def test_pass(self):
        checks, status = rob.walk_forward_checks(self._windows(), rob.summarize_windows(self._windows()))
        assert status == "pass", checks
        assert [c["rule"] for c in checks] == ["window_count", "window_win_rate", "losing_streak", "worst_window_excess"]

    def test_warning_when_a_non_severe_rule_fails(self):
        windows = self._windows()
        windows[1]["excess"] = -0.12  # 最差窗超额 -12%:只触发 worst_window_excess,未到 -20% 的严重线
        summary = rob.summarize_windows(windows)
        checks, status = rob.walk_forward_checks(windows, summary)
        assert status == "warning"
        assert [c["rule"] for c in checks if not c["passed"]] == ["worst_window_excess"]

    def test_fail_when_severe(self):
        windows = self._windows()
        for w in windows:
            w["excess"] = -0.02
        _, status = rob.walk_forward_checks(windows, rob.summarize_windows(windows))
        assert status == "fail"  # 跑赢占比 0 低于 0.35
        windows = self._windows()
        windows[1]["excess"] = -0.25
        _, status = rob.walk_forward_checks(windows, rob.summarize_windows(windows))
        assert status == "fail"  # 最差窗超额低于 -20%

    def test_without_benchmark_only_count_is_judged(self):
        windows = [{"index": i, "excess": None, "strategy_return": 0.01} for i in range(1, 4)]
        checks, status = rob.walk_forward_checks(windows, rob.summarize_windows(windows))
        assert status == "warning"  # 跑赢占比无法评估 → 不判通过,也不直接判失败
        assert [c["rule"] for c in checks if not c["passed"]] == ["window_win_rate"]


class TestWalkForwardEndToEnd:
    def test_full_report_structure(self):
        dates = _dates(12)
        values = [100, 101, 102, 100, 110, 99, 101, 102, 103, 104, 105, 106]
        bench = [50] * 6 + [51] * 6
        result = rob.walk_forward(_series(dates, values), _series(dates, bench), None, train_days=3, test_days=2)
        assert result["kind"] == "walk_forward" and result["status"] in {"pass", "warning", "fail"}
        assert result["window_count"] == 4 and result["tail_days"] == 1 and result["trading_days"] == 12
        assert (result["start"], result["end"]) == ("2024-01-01", "2024-01-12")
        assert len(result["windows"]) == 4 and result["windows"][0]["closed_trades"] == 0

    def test_insufficient_range(self):
        dates = _dates(6)
        result = rob.walk_forward(_series(dates, [100] * 6))
        assert result["status"] == "insufficient" and result["window_count"] == 0

    def test_format(self):
        dates = _dates(12)
        result = rob.walk_forward(_series(dates, [100 + i for i in range(12)]), None, None, train_days=3, test_days=2)
        text = rob.format_walk_forward(result)
        assert "## 滚动窗口稳定性" in text and "判定:" in text and "### 判定规则" in text
        assert "window_count" in text and "观察期 3 天 / 测试窗 2 天" in text


class TestClassifyRegimes:
    def test_labels_by_moving_average_deviation(self):
        dates = _dates(6)
        labels = rob.classify_regimes(dates, [100, 100, 100, 110, 80, 100], ma_days=3, band=0.02)
        # 均线:i2=100(偏离 0 → 震荡);i3=103.33(110 高出 6.5% → 上行);
        #      i4=96.67(80 低 17.2% → 下行);i5=96.67(100 高 3.4% → 上行)
        assert [labels[d] for d in dates] == [None, None, "side", "up", "down", "up"]

    def test_band_controls_side_classification(self):
        dates = _dates(4)
        labels = rob.classify_regimes(dates, [100, 100, 100, 103], ma_days=3, band=0.02)
        assert labels[dates[3]] == "side"  # 偏离 103/101-1 = 2.0%,不超过阈值
        labels = rob.classify_regimes(dates, [100, 100, 100, 103], ma_days=3, band=0.01)
        assert labels[dates[3]] == "up"

    def test_ma_days_validation(self):
        with pytest.raises(ValueError):
            rob.classify_regimes(_dates(3), [1, 1, 1], ma_days=1)


class TestRegimeSegments:
    def _data(self):
        dates = _dates(6)
        strategy = _series(dates, [100, 100, 100, 101, 99, 100])
        bench = _series(dates, [100, 100, 100, 110, 80, 100])
        return dates, strategy, bench

    def test_hand_computed_segments(self):
        dates, strategy, bench = self._data()
        trades = [
            _fill("2024-01-01", "000001.XSHE", "BUY", 10.0), _fill("2024-01-04", "000001.XSHE", "SELL", 9.0),
            _fill("2024-01-01", "600000.XSHG", "BUY", 20.0), _fill("2024-01-05", "600000.XSHG", "SELL", 21.0),
        ]
        result = rob.regime_segments(strategy, bench, trades, ma_days=3, band=0.02)
        assert (result["warmup_days"], result["classified_days"]) == (1, 4)
        segs = result["regimes"]
        assert [segs[k]["days"] for k in rob.REGIME_ORDER] == [2, 1, 1]
        assert [segs[k]["share"] for k in rob.REGIME_ORDER] == [0.5, 0.25, 0.25]
        # 上行日(01-04、01-06):策略 100 → 101 → 100,按日复利 101/99 - 1;基准 110/100 × 100/80 - 1
        assert segs["up"]["strategy_return"] == pytest.approx(101 / 99 - 1, abs=1e-6)
        assert segs["up"]["benchmark_return"] == pytest.approx(1.1 * 1.25 - 1, abs=1e-6)
        assert segs["up"]["excess"] == pytest.approx((101 / 99 - 1) - 0.375, abs=1e-6)
        assert segs["up"]["daily_win_rate"] == 0.0 and segs["up"]["max_drawdown"] == pytest.approx(100 / 101 - 1, abs=1e-6)
        assert segs["up"]["benchmark_max_drawdown"] == pytest.approx(100 / 110 - 1, abs=1e-6)
        # 下行日(01-05):策略 -1.98%,基准 -27.27% → 跑赢,回撤无(单日)
        assert segs["down"]["strategy_return"] == pytest.approx(99 / 101 - 1, abs=1e-6)
        assert segs["down"]["benchmark_return"] == pytest.approx(80 / 110 - 1, abs=1e-6)
        assert segs["down"]["daily_win_rate"] == 1.0 and segs["down"]["max_drawdown"] == 0.0
        assert segs["down"]["volatility"] is None  # 单日无法计算波动
        # 震荡日(01-03):双方当日收益均为 0
        assert segs["side"]["strategy_return"] == 0.0 and segs["side"]["benchmark_return"] == 0.0
        assert segs["side"]["daily_win_rate"] == 0.0
        # 成交按出场日所属状态归集:01-04(上行)亏损一笔,01-05(下行)盈利一笔
        assert (segs["up"]["closed_trades"], segs["up"]["trade_win_rate"]) == (1, 0.0)
        assert (segs["down"]["closed_trades"], segs["down"]["trade_win_rate"]) == (1, 1.0)
        assert result["status"] == "pass"
        assert [c["rule"] for c in result["checks"]] == [
            "regime_coverage", "down_drawdown", "down_defensive", "regime_alpha",
        ]

    def test_missing_regime_is_reported_as_zero_days_and_skipped_in_checks(self):
        dates = _dates(8)
        strategy = _series(dates, [100, 100, 100, 101, 102, 103, 104, 105])
        # 基准一路上行:自首个可分类日起,每个交易日相对 3 日均线的偏离都 > 2%,
        # 全程只有"上行"一种状态(首个可分类日的均线含自身,所以起点要足够陡)
        bench = _series(dates, [100, 100, 110, 116, 122, 128, 135, 142])
        result = rob.regime_segments(strategy, bench, ma_days=3, band=0.02)
        assert result["regimes"]["down"]["days"] == 0 and result["regimes"]["side"]["days"] == 0
        assert result["regimes"]["down"]["strategy_return"] is None
        assert [c["rule"] for c in result["checks"]] == ["regime_coverage"]  # 只有上行一种状态
        assert result["status"] == "insufficient"

    def test_fail_when_downside_drawdown_too_deep(self):
        dates = _dates(8)
        # 基准:01-04 / 01-05 上行(高于 3 日均线),01-06 / 01-07 下行(低于 3 日均线),01-08 上行
        # 策略:上行日持平,下行日 90 → 60(回撤 -33%,且比基准跌得多)
        strategy = _series(dates, [100, 100, 100, 100, 100, 90, 60, 100])
        bench = _series(dates, [100, 100, 100, 110, 111, 80, 79, 100])
        result = rob.regime_segments(strategy, bench, ma_days=3, band=0.02)
        down = result["regimes"]["down"]
        assert down["days"] == 2 and down["max_drawdown"] == pytest.approx(60 / 90 - 1, abs=1e-6)
        assert result["status"] == "fail"
        # 下行市回撤超限,且下行市收益(-40%)比基准(-28.8%)低 11 个百分点以上
        assert [c["rule"] for c in result["checks"] if not c["passed"]] == ["down_drawdown", "down_defensive"]

    def test_errors(self):
        dates, strategy, bench = self._data()
        with pytest.raises(ValueError, match="基准净值不足"):
            rob.regime_segments(strategy, None)
        with pytest.raises(ValueError, match="基准净值不足 60"):
            rob.regime_segments(strategy, bench, ma_days=60)
        with pytest.raises(ValueError, match="策略净值序列不足"):
            rob.regime_segments(_series(dates[:1], [100]), bench)

    def test_format(self):
        dates, strategy, bench = self._data()
        text = rob.format_regimes(rob.regime_segments(strategy, bench, ma_days=3, band=0.02))
        assert "## 市场状态分段压力测试" in text
        assert "| 上行 | 2 |" in text and "| 震荡 | 1 |" in text and "| 下行 | 1 |" in text
