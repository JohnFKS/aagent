"""回测后跟踪清单:规则表驱动、纯函数、阈值可手算复核。"""

from __future__ import annotations

from aquant.verify.tracking import (
    build_tracking_checklist,
    format_tracking_checklist,
)


class TestBuildTrackingChecklist:
    def test_empty_backtest_triggers_signal_and_benchmark_rules(self):
        items = build_tracking_checklist(
            {"total_returns": 0.0, "max_drawdown": 0.0}, trades=[]
        )
        keys = {i["key"] for i in items}
        assert {"zero_trades", "no_benchmark", "forward_untracked"} <= keys
        assert [i["kind"] for i in items] == ["信号", "口径", "验证"]
        assert all(i["value"] is not None and i["note"] for i in items)

    def test_risk_cost_and_execution_rules(self):
        items = build_tracking_checklist(
            {
                "total_returns": 0.12, "max_drawdown": 0.42, "turnover": 0.35,
                "benchmark_total_returns": 0.08,
            },
            trades=[{"side": "buy"}],
            attribution={
                "clues": ["亏损高度集中:最差 3 笔贡献 80%", "收益高度依赖单一标的:600519"],
                "execution": {"open_auction_fills": 4},
                "trades": {"win_rate": 0.32, "closed_count": 12},
            },
        )
        keys = {i["key"] for i in items}
        assert {
            "loss_concentration", "single_instrument", "deep_drawdown",
            "high_turnover", "open_auction_slippage", "low_win_rate",
        } <= keys
        assert "no_benchmark" not in keys and "zero_trades" not in keys
        by_key = {i["key"]: i for i in items}
        assert by_key["deep_drawdown"]["value"] == "42.0%"
        assert by_key["low_win_rate"]["value"] == "32%"
        assert by_key["open_auction_slippage"]["value"] == "4 笔"

    def test_robustness_and_forward_suppress_defaults(self):
        items = build_tracking_checklist(
            {"benchmark_total_returns": 0.01},
            trades=[{"side": "buy"}],
            robustness={"kind": "walk_forward", "status": "fail"},
            forward={"d1": {"n": 2, "avg": 1.0, "win": 50.0}},
        )
        keys = {i["key"] for i in items}
        assert "robustness_fail" in keys
        assert "forward_untracked" not in keys

    def test_low_win_rate_needs_enough_closed_trades(self):
        items = build_tracking_checklist(
            {}, trades=[{"side": "buy"}],
            attribution={"trades": {"win_rate": 0.2, "closed_count": 2}},
        )
        assert "low_win_rate" not in {i["key"] for i in items}

    def test_bad_rule_input_does_not_break_checklist(self):
        class Bad:
            def __float__(self):
                raise RuntimeError("broken")

        items = build_tracking_checklist(
            {"turnover": Bad(), "benchmark_total_returns": 0.0},
            trades=[{"side": "buy"}],
        )
        assert "high_turnover" not in {i["key"] for i in items}
        assert "forward_untracked" in {i["key"] for i in items}


class TestReportIntegration:
    def test_backtest_report_renders_checklist(self):
        from aquant.agents.reporting import format_backtest_report

        report = format_backtest_report({
            "metrics": {"total_returns": 0.0, "max_drawdown": 0.0},
            "trades": [],
        })
        assert "### 下一步跟踪清单" in report
        assert "**信号**" in report and "零成交" in report
        assert "**口径**" in report


class TestFormatTrackingChecklist:
    def test_groups_and_fallback(self):
        items = build_tracking_checklist({"total_returns": 0.0}, trades=[])
        lines = format_tracking_checklist(items)
        assert any("**信号**" in l for l in lines)
        assert any("零成交" in l for l in lines)
        assert "滚动窗口稳定性检查" in "\n".join(format_tracking_checklist([]))
