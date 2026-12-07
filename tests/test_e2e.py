"""端到端集成测试:四层校验全链路。

链路:SyntheticSource → build_bundle(Layer 2) → run_backtest(Layer 1 门禁 + Layer 3 注入)
     → layered_verification(Layer 4)
"""

from pathlib import Path

import pandas as pd
import pytest

from aquant.runner.backtest import (
    BacktestExecutionError,
    StrategyValidationError,
    key_metrics,
    run_backtest,
)
from aquant.verify.attribution import compute_from_result
from aquant.verify.pipeline import layered_verification
from aquant.validation.findings import RuleId, Severity

DEMO = Path(__file__).resolve().parents[1] / "strategies" / "demo_ma_cross.py"
NEXT_OPEN = Path(__file__).resolve().parents[1] / "strategies" / "next_open_ma_cross.py"
BAD_SHIFT = (
    Path(__file__).resolve().parents[1] / "strategies" / "bad_examples" / "lookahead_shift.py"
)


@pytest.fixture(scope="module")
def bundle(tmp_path_factory) -> Path:
    from aquant.data.bundle import build_bundle
    from aquant.data.synthetic_source import SyntheticSource

    out = tmp_path_factory.mktemp("bundle")
    src = SyntheticSource(n_instruments=3, start="2022-01-04", end="2024-12-31", seed=42)
    return build_bundle([src], out)


@pytest.fixture(scope="module")
def demo_code() -> str:
    return DEMO.read_text(encoding="utf-8")


class TestE2E:
    def test_good_strategy_backtest_runs(self, bundle, demo_code):
        """合规策略在合成 bundle 上真实跑通,成本与保守参数生效。"""
        result = run_backtest(demo_code, "2023-01-03", "2024-06-28", bundle_path=bundle)
        assert not result.verdict.has_error
        m = key_metrics(result)
        assert m["trading_days"] and m["trading_days"] > 100
        # 净值序列存在
        assert len(result.portfolio) > 100

    def test_cost_applied(self, bundle, demo_code):
        """手续费/印花税必然生效:策略发生交易时,成本 > 0(从成交明细聚合)。"""
        result = run_backtest(demo_code, "2023-01-03", "2024-06-28", bundle_path=bundle)
        assert len(result.trades) > 0
        assert isinstance(result.trades, pd.DataFrame)  # 6.5.0: 成交明细为 DataFrame
        commission = float(result.trades["commission"].sum())
        tax = float(result.trades["tax"].sum())
        assert commission > 0  # 万八佣金 + 最低 5 元
        assert tax >= 0
        m = key_metrics(result)
        assert m["total_commission"] == pytest.approx(commission, abs=0.01)
        assert m["trading_days"] > 100

    def test_lookahead_strategy_rejected_before_run(self, bundle):
        """未来函数策略在校验层被拒,绝不进入回测。"""
        code = BAD_SHIFT.read_text(encoding="utf-8")
        with pytest.raises(StrategyValidationError) as exc:
            run_backtest(code, "2023-01-03", "2024-06-28", bundle_path=bundle)
        assert any(f.rule == RuleId.AST_SHIFT_NEGATIVE for f in exc.value.verdict.findings)

    def test_aggressive_override_rejected(self, bundle, demo_code):
        """用户试图注入零滑点 → 拒绝执行。"""
        with pytest.raises(StrategyValidationError):
            run_backtest(
                demo_code, "2023-01-03", "2024-06-28", bundle_path=bundle,
                mod_overrides={"sys_simulation": {"slippage": 0.0}},
            )

    def test_layered_verification(self, bundle, demo_code):
        """Layer 4:IS→OOS 两段回测 + 对比报告生成。"""
        lv = layered_verification(demo_code, "2022-01-04", "2024-12-31", bundle_path=bundle)
        assert lv.is_split > "2022-01-04"
        assert lv.comparison["status"] in {"pass", "warning", "fail"}
        assert len(lv.paper_checklist) >= 6
        report = lv.to_report()
        assert "样本内 IS" in report and "样本外 OOS" in report and "模拟盘" in report


class TestNextOpenExecution:
    """「收盘记信号、次日 open_auction 下单」示例策略:真实回测里全部按开盘价成交且不计滑点。"""

    def test_sample_fills_at_open_without_slippage(self, bundle):
        import h5py

        result = run_backtest(NEXT_OPEN.read_text(encoding="utf-8"), "2023-01-03", "2024-06-28", bundle_path=bundle)
        warned = [f for f in result.verdict.findings if f.rule == RuleId.AST_OPEN_AUCTION_NO_SLIPPAGE]
        assert len(warned) == 1 and warned[0].severity is Severity.WARNING
        assert not result.verdict.has_error

        trades = result.trades
        assert len(trades) > 0
        stamps = pd.to_datetime(trades["trading_datetime"])
        assert (stamps.dt.strftime("%H:%M:%S") == "00:00:00").all(), "集合竞价成交的时间戳均为当日 00:00"

        # 逐笔对照 bundle 开盘价:成交价 = 当日开盘价,不加 / 减滑点
        with h5py.File(bundle / "stocks.h5") as h5:
            rows = h5["000001.XSHE"][:]
        opens = {int(r["datetime"]) // 1_000_000: float(r["open"]) for r in rows}
        for t in trades.to_dict("records"):
            day = int(pd.Timestamp(t["trading_datetime"]).strftime("%Y%m%d"))
            assert t["last_price"] == pytest.approx(opens[day], abs=1e-4), (day, t["last_price"], opens[day])
            assert not (
                t["last_price"] == pytest.approx(opens[day] * 1.002, abs=1e-4)
                or t["last_price"] == pytest.approx(opens[day] * 0.998, abs=1e-4)
            )

        # 归因的执行画像:全部计入集合竞价,少计滑点 = 成交金额 × 0.2%
        attr = compute_from_result(result)
        turnover = float((trades["last_price"] * trades["last_quantity"]).sum())
        assert attr["execution"]["open_auction_fills"] == len(trades)
        assert attr["execution"]["bar_fills"] == 0
        assert attr["execution"]["missing_slippage"] == pytest.approx(turnover * 0.002, abs=0.01)
        assert any("集合竞价" in c and "成本口径提示" in c for c in attr["clues"])
