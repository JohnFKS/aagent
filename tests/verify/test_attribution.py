"""回测归因(aquant.verify.attribution)测试:全部手算可复核,零网络、无 LLM。

覆盖:
- 回撤区间:峰值/谷底/修复日、深度、历时,未修复段,嵌套回撤不重复计数,空与单边序列;
- 分期收益:月度/年度(首期以序列首值为基),基准同期与超额,窗口收益;
- 分笔:FIFO 配对、费用按数量分摊、部分平仓、超卖忽略、DataFrame / 对象两种输入;
- 汇总入口:compute_attribution / compute_from_result(异常降级 None)/ 精简版;
- 线索:亏损集中、单一标的依赖、最差标的、系统性回撤 vs 策略自身回撤、最差月份、胜率盈亏比;
- 执行口径:集合竞价(次日开盘价、不计滑点)与 bar 内成交的笔数 / 金额、少计滑点估算;
- Markdown 渲染。
"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytest

from aquant.verify.attribution import (
    attribution_clues,
    closed_trades,
    compact_attribution,
    compute_attribution,
    compute_from_result,
    drawdown_episodes,
    execution_profile,
    format_attribution,
    period_returns,
    window_return,
)


def _dates(n: int, start: str = "2024-01-02") -> list[str]:
    d0 = date.fromisoformat(start)
    return [(d0 := date.fromordinal(d0.toordinal() + i)).isoformat() for i in range(n)]


# ---------------------------------------------------------------------------
# 回撤区间
# ---------------------------------------------------------------------------
class TestDrawdownEpisodes:
    def test_peak_trough_recovery(self):
        d = _dates(6)
        eps = drawdown_episodes(d, [100, 120, 90, 95, 130, 125])
        assert len(eps) == 2
        first = eps[0]
        assert (first["peak_date"], first["trough_date"], first["recovery_date"]) == (d[1], d[2], d[4])
        assert first["depth"] == pytest.approx(90 / 120 - 1)
        assert (first["days_to_trough"], first["days_to_recover"], first["ongoing"]) == (1, 2, False)
        # 末尾未修复的一段:130 → 125,序列结束仍在回撤中
        last = eps[1]
        assert (last["peak_date"], last["trough_date"], last["recovery_date"]) == (d[4], d[5], None)
        assert last["ongoing"] is True and last["days_to_recover"] is None
        assert last["depth"] == pytest.approx(125 / 130 - 1)

    def test_nested_drawdown_counts_once(self):
        """回撤途中的反弹与新低都属于同一段,不拆成多段。"""
        d = _dates(6)
        eps = drawdown_episodes(d, [100, 110, 95, 105, 90, 130])
        assert len(eps) == 1
        assert (eps[0]["peak_date"], eps[0]["trough_date"], eps[0]["recovery_date"]) == (d[1], d[4], d[5])
        assert eps[0]["depth"] == pytest.approx(90 / 110 - 1)
        assert (eps[0]["days_to_trough"], eps[0]["days_to_recover"]) == (3, 1)

    def test_top_limits_and_ordering(self):
        d = _dates(10)
        eps = drawdown_episodes(d, [100, 99, 100, 90, 100, 95, 100, 80, 100, 100], top=2)
        assert [round(e["depth"], 4) for e in eps] == [round(80 / 100 - 1, 4), round(90 / 100 - 1, 4)]

    @pytest.mark.parametrize("values", [[], [1.0], [1.0, 1.0, 1.0], [1.0, 1.1, 1.2, 1.3]])
    def test_no_drawdown_cases(self, values):
        assert drawdown_episodes(_dates(len(values)), values) == []


# ---------------------------------------------------------------------------
# 分期收益与窗口收益
# ---------------------------------------------------------------------------
class TestPeriodReturns:
    DATES = ["2024-01-02", "2024-01-31", "2024-02-01", "2024-02-29", "2024-03-01", "2024-03-29"]
    VALUES = [100.0, 110.0, 104.5, 115.0, 110.0, 121.0]

    def test_monthly(self):
        out = period_returns(self.DATES, self.VALUES)
        assert [p["period"] for p in out] == ["2024-01", "2024-02", "2024-03"]
        # 首期以序列首值 100 为基;之后以上期末净值为基
        assert [p["return"] for p in out] == pytest.approx([0.10, 115 / 110 - 1, 121 / 115 - 1])
        assert all(p["benchmark_return"] is None and p["excess"] is None for p in out)

    def test_monthly_with_benchmark(self):
        bench = (self.DATES, [100.0, 105.0, 105.0, 102.9, 102.9, 107.0])
        out = period_returns(self.DATES, self.VALUES, bench)
        assert [p["benchmark_return"] for p in out] == pytest.approx([0.05, 102.9 / 105 - 1, 107 / 102.9 - 1])
        assert [p["excess"] for p in out] == pytest.approx([p["return"] - p["benchmark_return"] for p in out])

    def test_yearly(self):
        dates = ["2023-12-29", "2024-01-02", "2024-12-31", "2025-01-02", "2025-12-31"]
        out = period_returns(dates, [100.0, 101.0, 110.0, 112.0, 121.0], yearly=True)
        # 2023 只有一个点(首值即基)→ 0;2024 以上期末值 100 为基;2025 以上期末值 110 为基
        assert [(p["period"], p["return"]) for p in out] == [
            ("2023", pytest.approx(0.0)), ("2024", pytest.approx(0.10)), ("2025", pytest.approx(121 / 110 - 1)),
        ]

    def test_window_return(self):
        d = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
        v = [100.0, 110.0, 99.0, 104.0]
        assert window_return(d, v, "2024-01-03", "2024-01-04") == pytest.approx(99 / 110 - 1)
        # 起止落在非交易日:取当日或之前最近的值
        assert window_return(d, v, "2024-01-01", "2024-01-06") == pytest.approx(104 / 100 - 1)
        assert window_return(d, v, "2024-02-01", "2024-02-02") is None  # 窗口内无数据
        assert window_return([], [], "2024-01-01", "2024-01-02") is None


# ---------------------------------------------------------------------------
# 分笔:FIFO 配对
# ---------------------------------------------------------------------------
TRADES = [
    {"datetime": "2024-01-02 00:00", "order_book_id": "600519.XSHG", "side": "BUY",
     "last_price": 10.0, "last_quantity": 100, "commission": 5.0, "tax": 0.0},
    {"datetime": "2024-01-05 00:00", "order_book_id": "600519.XSHG", "side": "BUY",
     "last_price": 12.0, "last_quantity": 100, "commission": 5.0, "tax": 0.0},
    {"datetime": "2024-01-10 00:00", "order_book_id": "600519.XSHG", "side": "SELL",
     "last_price": 11.0, "last_quantity": 150, "commission": 5.0, "tax": 5.0},
]


class TestClosedTrades:
    def test_fifo_partial_fill_and_fee_allocation(self):
        closed, open_lots = closed_trades(TRADES)
        assert open_lots == 1  # 第二批还剩 50 股未卖
        assert len(closed) == 2
        first, second = closed
        assert (first["entry_date"], first["exit_date"], first["quantity"]) == ("2024-01-02", "2024-01-10", 100)
        # 卖出端费用 10 元按数量分摊:第一批承担 100/150
        assert first["pnl"] == pytest.approx((11 - 10) * 100 - 5 - 10 * 100 / 150)
        assert first["return_pct"] == pytest.approx(first["pnl"] / 1000)
        assert first["holding_days"] == 8
        assert second["entry_price"] == 12.0 and second["quantity"] == 50
        # 第二批的买入费用 5 元按数量分摊:50/100
        assert second["pnl"] == pytest.approx((11 - 12) * 50 - 5 * 50 / 100 - 10 * 50 / 150)

    def test_dataframe_and_object_inputs(self):
        df = pd.DataFrame([
            {"datetime": pd.Timestamp("2024-01-02"), "order_book_id": "000001.XSHE", "side": "BUY",
             "last_price": 20.0, "last_quantity": 200, "commission": 5.0, "tax": 0.0},
            {"datetime": pd.Timestamp("2024-01-03"), "order_book_id": "000001.XSHE", "side": "SELL",
             "last_price": 21.0, "last_quantity": 200, "commission": 5.0, "tax": 4.2},
        ])
        closed, open_lots = closed_trades(df)
        assert open_lots == 0 and len(closed) == 1
        assert closed[0]["pnl"] == pytest.approx((21 - 20) * 200 - 5 - 5 - 4.2)

        class Trade:
            def __init__(self, day: str, side: str, price: float, commission: float, tax: float) -> None:
                self.datetime, self.side, self.last_price = day, side, price
                self.order_book_id, self.last_quantity = "000001.XSHE", 100
                self.commission, self.tax = commission, tax

        closed, open_lots = closed_trades([
            Trade("2024-02-01", "BUY", 10.0, 5.0, 0.0), Trade("2024-02-03", "SELL", 11.0, 5.0, 5.0),
        ])
        assert open_lots == 0 and closed[0]["pnl"] == pytest.approx(85.0)  # (11-10)*100 - 5 - 10
        assert (closed[0]["entry_date"], closed[0]["exit_date"], closed[0]["holding_days"]) == (
            "2024-02-01", "2024-02-03", 2,
        )

    def test_sell_without_holdings_is_ignored(self):
        _, open_lots = closed_trades([TRADES[2]])
        assert open_lots == 0

    def test_by_instrument_summary(self):
        attr = compute_attribution(_curve(5), TRADES)
        agg = attr["trades"]["by_instrument"]
        assert len(agg) == 1 and agg[0]["order_book_id"] == "600519.XSHG"
        assert agg[0]["count"] == 2 and agg[0]["win_rate"] == 0.5
        assert agg[0]["pnl"] == pytest.approx(sum(t["pnl"] for t in closed_trades(TRADES)[0]), abs=0.01)


def _curve(n: int, start_value: float = 1_000_000.0, drift: float = 1.001) -> list[dict]:
    """单调上行的净值序列([{date, net_value}]),足够 compute_attribution 使用。"""
    return [{"date": d, "net_value": start_value * drift ** i} for i, d in enumerate(_dates(n))]


# ---------------------------------------------------------------------------
# 汇总入口
# ---------------------------------------------------------------------------
class TestComputeAttribution:
    def test_none_when_series_too_short(self):
        assert compute_attribution(None, []) is None
        assert compute_attribution(_curve(1), []) is None

    def test_full_structure(self):
        curve = [{"date": d, "net_value": v} for d, v in zip(
            ["2024-01-02", "2024-01-03", "2024-01-04"], [1.0, 0.8, 0.9],
        )]
        bench = [("2024-01-02", 100.0), ("2024-01-03", 98.0), ("2024-01-04", 99.0)]
        attr = compute_attribution(curve, [], bench)
        assert (attr["start"], attr["end"], attr["trading_days"]) == ("2024-01-02", "2024-01-04", 3)
        assert attr["total_return"] == pytest.approx(-0.1)
        assert attr["max_drawdown"] == pytest.approx(-0.2)
        assert attr["benchmark_total_return"] == pytest.approx(-0.01)
        assert attr["drawdowns"][0]["benchmark_return"] == pytest.approx(98 / 100 - 1)
        assert attr["drawdowns"][0]["ongoing"] is True
        assert [m["period"] for m in attr["monthly"]] == ["2024-01"]
        assert attr["trades"]["closed_count"] == 0 and attr["trades"]["win_rate"] is None
        assert attr["worst_months"][0]["return"] == pytest.approx(-0.1) and attr["best_months"] == []

    def test_dataframe_portfolio_prefers_total_value(self):
        idx = pd.to_datetime(["2024-01-02", "2024-01-03"])
        df = pd.DataFrame({"cash": [1_000_000.0, 1_000_000.0], "total_value": [1_000_000.0, 1_010_000.0]}, index=idx)
        attr = compute_attribution(df)
        assert attr["total_return"] == pytest.approx(0.01)
        assert attr["trades"]["open_lots"] == 0

    def test_compute_from_result_dict_and_object(self):
        class R:
            portfolio = _curve(4)
            trades: list = []
            benchmark_portfolio = None

        assert compute_from_result({"portfolio": _curve(4), "trades": []})["trading_days"] == 4
        assert compute_from_result(R())["trading_days"] == 4
        assert compute_from_result({"portfolio": "garbage", "trades": object()}) is None  # 非关键路径:降级 None

    def test_compute_from_result_attaches_clues(self):
        """入口函数附带规则线索 clues(接口响应直接可展示);无归因时为 None。"""
        curve = [{"date": d, "net_value": v} for d, v in zip(
            _dates(5), [1_000_000, 1_020_000, 900_000, 940_000, 1_030_000],
        )]
        out = compute_from_result({"portfolio": curve, "trades": TRADES})
        assert isinstance(out["clues"], list)
        assert any("最大回撤 -11.8% 发生在" in c for c in out["clues"])
        assert compute_attribution(curve, TRADES).get("clues") is None  # 纯数值函数不带线索
        assert compute_from_result({"portfolio": _curve(1)}) is None

    def test_compact(self):
        assert compact_attribution(None) is None
        attr = compute_attribution(_curve(5), TRADES)
        small = compact_attribution(attr)
        assert set(small) == {"total_return", "max_drawdown", "benchmark_total_return", "drawdowns",
                              "worst_months", "best_months", "clues", "trades",
                              "execution", "missing_slippage_return"}
        assert "monthly" not in small and "yearly" not in small
        assert small["trades"]["worst"] == attr["trades"]["worst"]
        # 未带 clues 的归因(如 optimize 的轮次摘要)在精简时补算,便于前端版本时间线展示
        assert small["clues"] == attribution_clues(attr)
        full = compute_from_result({"portfolio": _curve(5), "trades": TRADES})
        assert compact_attribution(full)["clues"] == full["clues"]


# ---------------------------------------------------------------------------
# 执行口径:集合竞价成交(次日开盘价,不计滑点)vs bar 内成交
# ---------------------------------------------------------------------------
AUCTION_FILL = {"trading_datetime": "2024-01-02 00:00:00", "datetime": "2024-01-02 00:00:00",
                "order_book_id": "000001.XSHE", "side": "BUY", "last_price": 10.0, "last_quantity": 1000,
                "commission": 8.0, "tax": 0.0}
BAR_FILL = {"trading_datetime": "2024-01-02 15:00:00", "datetime": "2024-01-02 15:00:00",
            "order_book_id": "000001.XSHE", "side": "BUY", "last_price": 10.0, "last_quantity": 500,
            "commission": 5.0, "tax": 0.0}
AUCTION_SELL = {**AUCTION_FILL, "trading_datetime": "2024-01-03 00:00:00", "datetime": "2024-01-03 00:00:00",
                "side": "SELL", "last_price": 11.0, "last_quantity": 1500, "commission": 13.2, "tax": 16.5}


class TestExecutionProfile:
    def test_mixed_fills_hand_calc(self):
        """集合竞价 2 笔(1000×10 + 1500×11 = 26,500)+ bar 内 1 笔(500×10 = 5,000)。"""
        ex = execution_profile(pd.DataFrame([AUCTION_FILL, BAR_FILL, AUCTION_SELL]))
        assert (ex["open_auction_fills"], ex["bar_fills"]) == (2, 1)
        assert ex["open_auction_turnover"] == pytest.approx(26_500)
        assert ex["bar_turnover"] == pytest.approx(5_000)
        assert ex["slippage_rate"] == 0.002
        assert ex["missing_slippage"] == pytest.approx(53.0)  # 26,500 × 0.2%

    def test_datetime_objects_and_rows_without_time(self):
        """pandas Timestamp / datetime 对象按时刻判断;没有时间信息的明细按 bar 内成交处理。"""
        rows = [
            {**AUCTION_FILL, "trading_datetime": pd.Timestamp("2024-01-02 00:00:00"), "datetime": pd.Timestamp("2024-01-02 00:00:00")},
            {**BAR_FILL, "trading_datetime": datetime(2024, 1, 2, 15, 0), "datetime": datetime(2024, 1, 2, 15, 0)},
            {"datetime": date(2024, 1, 3), "order_book_id": "000001.XSHE", "side": "SELL",
             "last_price": 11.0, "last_quantity": 100},
        ]
        ex = execution_profile(rows)
        assert (ex["open_auction_fills"], ex["bar_fills"]) == (1, 2)
        assert ex["missing_slippage"] == pytest.approx(10_000 * 0.002)

    def test_empty_and_all_bar_fills_have_no_missing_slippage(self):
        assert execution_profile(None)["missing_slippage"] == 0.0
        ex = execution_profile([BAR_FILL])
        assert ex["open_auction_fills"] == 0 and ex["bar_fills"] == 1 and ex["missing_slippage"] == 0.0

    def test_attribution_fields_clue_and_markdown(self):
        curve = [("2024-01-02", 1_000_000.0), ("2024-01-03", 1_001_000.0)]
        trades = [AUCTION_FILL, BAR_FILL, AUCTION_SELL]
        attr = compute_attribution(curve, trades)
        assert attr["execution"]["open_auction_fills"] == 2
        assert attr["missing_slippage_return"] == pytest.approx(53 / 1_000_000)
        clue = [c for c in attribution_clues(attr) if "集合竞价" in c]
        assert len(clue) == 1
        assert "2 笔成交发生在集合竞价" in clue[0] and "53 元" in clue[0] and "0.5 bp" in clue[0]
        assert "成本口径提示而非策略缺陷" in clue[0]
        md = format_attribution(attr)
        assert "成交口径:2 笔为集合竞价成交(次日开盘价,**未计滑点**),1 笔为 bar 内成交" in md
        assert compact_attribution(attr)["execution"] == attr["execution"]

    def test_bar_only_trades_do_not_mention_execution(self):
        curve = [("2024-01-02", 1_000_000.0), ("2024-01-03", 1_001_000.0)]
        attr = compute_attribution(curve, [BAR_FILL])
        assert attr["missing_slippage_return"] == 0.0
        assert not [c for c in attribution_clues(attr) if "集合竞价" in c]
        assert "未计滑点" not in format_attribution(attr)


# ---------------------------------------------------------------------------
# 线索
# ---------------------------------------------------------------------------
def _trade(oid: str, pnl: float, exit_day: int = 10) -> dict:
    return {"order_book_id": oid, "entry_date": f"2024-01-0{exit_day - 2}", "exit_date": f"2024-01-{exit_day:02d}",
            "quantity": 100, "entry_price": 10.0, "exit_price": 10.0 + pnl / 100, "pnl": pnl,
            "return_pct": pnl / 1000, "holding_days": 2}


def _attr(closed: list[dict], depth: float | None = None, bench: float | None = None,
          worst_months: list[dict] | None = None) -> dict:
    wins = [t for t in closed if t["pnl"] > 0]
    losses = [t for t in closed if t["pnl"] < 0]
    gw, gl = sum(t["pnl"] for t in wins), -sum(t["pnl"] for t in losses)
    by_inst: dict[str, dict] = {}
    for t in closed:
        a = by_inst.setdefault(t["order_book_id"], {"order_book_id": t["order_book_id"], "count": 0, "pnl": 0.0, "wins": 0})
        a["count"] += 1
        a["pnl"] += t["pnl"]
        a["wins"] += t["pnl"] > 0
    for a in by_inst.values():
        a["win_rate"] = a["wins"] / a["count"]
    return {
        "total_return": -0.05, "max_drawdown": depth,
        "drawdowns": [] if depth is None else [{
            "peak_date": "2024-02-01", "trough_date": "2024-03-01", "recovery_date": None,
            "depth": depth, "benchmark_return": bench, "days_to_trough": 20, "days_to_recover": None, "ongoing": True,
        }],
        "worst_months": worst_months or [], "best_months": [],
        "trades": {
            "closed_count": len(closed), "open_lots": 0,
            "win_rate": len(wins) / len(closed) if closed else None,
            "gross_profit": gw, "gross_loss": gl,
            "profit_loss_ratio": (gw / len(wins)) / (gl / len(losses)) if wins and losses and gl else None,
            "worst": sorted(closed, key=lambda t: t["pnl"])[:5],
            "best": sorted(closed, key=lambda t: t["pnl"], reverse=True)[:5],
            "by_instrument": sorted(by_inst.values(), key=lambda a: a["pnl"], reverse=True),
        },
    }


class TestAttributionClues:
    def test_empty(self):
        assert attribution_clues(None) == []

    def test_loss_concentration(self):
        closed = [_trade("000001.XSHE", -1000), _trade("000002.XSHE", -900), _trade("600519.XSHG", -800),
                  _trade("600036.XSHG", 50), _trade("000858.XSHE", 40)]
        clues = attribution_clues(_attr(closed))
        assert any("亏损高度集中" in c and "100%" in c and "000001.XSHE" in c for c in clues)

    def test_loss_concentration_counts_only_losers(self):
        # 最差 5 笔里混有 2 笔盈利单:只按 3 笔亏损单计数与求和
        closed = [_trade("000001.XSHE", -1000), _trade("000002.XSHE", -900), _trade("600519.XSHG", -800),
                  _trade("600036.XSHG", 400), _trade("000858.XSHE", 300)]
        clues = attribution_clues(_attr(closed))
        assert any("最差 3 笔亏损交易贡献了 100% 的已实现亏损(合计 2700 元,涉及 000001.XSHE、000002.XSHE、600519.XSHG)" in c
                   for c in clues)
        assert not any("最差 5 笔" in c for c in clues)
        # 只有 2 笔亏损单:不足 3 笔,不下"集中"结论
        few = [_trade("000001.XSHE", -1000), _trade("600036.XSHG", 50), _trade("000858.XSHE", 40)]
        assert not any("亏损高度集中" in c for c in attribution_clues(_attr(few)))

    def test_single_instrument_dependence_and_laggard(self):
        closed = [_trade("600519.XSHG", 1000), _trade("600036.XSHG", 300), _trade("000001.XSHE", -200),
                  _trade("000002.XSHE", -50)]
        clues = attribution_clues(_attr(closed))
        # 净盈亏 1050,单一标的贡献 1000 → 95%
        assert any("收益高度依赖单一标的 600519.XSHG" in c and "95%" in c for c in clues)
        # 分标的按盈亏降序,末位即最差标的:000001.XSHE(-200 元,仅 1 笔,胜率 0%)→ 不下"持续"结论
        assert any("000001.XSHE 拖累" in c and "合计 -200 元" in c and "胜率 0%" in c for c in clues)
        assert not any("持续拖累" in c for c in clues)

    def test_single_instrument_above_total_and_repeated_laggard(self):
        # 单一标的盈利 1000 > 全部净盈亏 800:占比超过 100%,改用金额陈述而非百分比
        closed = [_trade("600519.XSHG", 1000), _trade("600036.XSHG", 200),
                  _trade("000001.XSHE", -200), _trade("000001.XSHE", -200)]
        clues = attribution_clues(_attr(closed))
        assert any("收益高度依赖单一标的 600519.XSHG(盈利 1000 元,超过策略全部已实现净盈亏 800 元,其余标的合计亏损)" in c
                   for c in clues)
        assert not any("贡献已实现盈亏" in c for c in clues)
        # 同一标的 2 笔均亏 → "持续拖累"
        assert any("000001.XSHE 持续拖累(已平仓 2 笔,合计 -400 元,胜率 0%)" in c for c in clues)

    def test_systemic_vs_own_drawdown(self):
        assert any("属系统性回撤" in c for c in attribution_clues(_attr([], depth=-0.2, bench=-0.15)))
        assert any("回撤主要来自策略自身" in c for c in attribution_clues(_attr([], depth=-0.2, bench=-0.02)))
        assert any("仍未修复" in c and "同期基准" not in c for c in attribution_clues(_attr([], depth=-0.2)))

    def test_worst_months_and_low_win_rate(self):
        closed = [_trade("A.XSHE", -100)] * 5 + [_trade("B.XSHE", 30)] * 3
        attr = _attr(closed, worst_months=[
            {"period": "2024-02", "return": -0.08, "benchmark_return": -0.05},
            {"period": "2024-03", "return": -0.03, "benchmark_return": 0.01},
        ])
        clues = attribution_clues(attr)
        assert any(c.startswith("最差 2 个月:2024-02 -8.0%、2024-03 -3.0%") for c in clues)
        assert not any("基准同步下跌" in c for c in clues)  # 有一个月基准是涨的,不下系统性结论
        assert any("胜率 38%" in c and "双低" in c for c in clues)

    def test_recovered_drawdown_wording(self):
        attr = _attr([], depth=-0.1)
        attr["drawdowns"][0].update(ongoing=False, recovery_date="2024-04-01", days_to_recover=15)
        assert any("15 个交易日后修复" in c for c in attribution_clues(attr))


class TestFormat:
    def test_renders_with_and_without_trades(self):
        text = format_attribution(compute_attribution(_curve(5), TRADES))
        assert "## 归因诊断" in text and "600519.XSHG" in text and "无下跌月份" in text
        bare = format_attribution(compute_attribution(_curve(3)))
        assert "无已平仓交易" in bare and "无回撤" in bare
        assert "无归因数据" in format_attribution(None)
