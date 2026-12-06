"""CLI(click)测试:Layer 4 扩展子命令 walkforward / regimes(合成 bundle,真实回测)。

其余子命令(validate / backtest / verify)的管线逻辑由 tests/test_e2e.py 直接覆盖,
这里只验证命令层的参数解析、退出码与输出形态。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from aquant.cli import main

STRATEGIES = Path(__file__).resolve().parents[1] / "strategies"
DEMO = STRATEGIES / "demo_ma_cross.py"
BAD_SHIFT = STRATEGIES / "bad_examples" / "lookahead_shift.py"
RANGE = ["--start", "2022-01-04", "--end", "2024-12-31"]


def _run(args: list[str]):
    result = CliRunner().invoke(main, args)
    assert result.exception is None, result.exception or result.output
    return result


class TestWalkForwardCommand:
    def test_prints_report(self, synthetic_bundle):
        result = _run(["walkforward", str(DEMO), *RANGE, "--bundle", str(synthetic_bundle),
                       "--train-days", "21", "--test-days", "21"])
        assert result.exit_code == 0
        assert "## 滚动窗口稳定性" in result.output and "判定:" in result.output
        assert "观察期 21 天 / 测试窗 21 天" in result.output

    def test_json_flag_outputs_full_result(self, synthetic_bundle):
        result = _run(["walkforward", str(DEMO), *RANGE, "--bundle", str(synthetic_bundle),
                       "--train-days", "21", "--test-days", "42", "--json"])
        assert result.exit_code == 0
        report = json.loads(result.output)
        assert report["kind"] == "walk_forward" and report["train_days"] == 21 and report["test_days"] == 42
        assert report["window_count"] == len(report["windows"]) > 10


class TestRegimesCommand:
    def test_prints_report(self, synthetic_bundle):
        result = _run(["regimes", str(DEMO), *RANGE, "--bundle", str(synthetic_bundle), "--ma-days", "20"])
        assert result.exit_code == 0
        assert "## 市场状态分段压力测试" in result.output
        assert "| 上行 |" in result.output and "| 下行 |" in result.output and "| 震荡 |" in result.output


class TestExitCodes:
    def test_invalid_strategy_exits_1(self, synthetic_bundle):
        for command in ("walkforward", "regimes"):
            result = CliRunner().invoke(main, [command, str(BAD_SHIFT), *RANGE, "--bundle", str(synthetic_bundle)])
            assert result.exit_code == 1, (command, result.output)

    def test_unexecutable_params_exit_3(self, synthetic_bundle):
        # 均线天数超过区间交易日数:无法划分市场状态 → 400 语义,CLI 退出码 3
        result = CliRunner().invoke(main, [
            "regimes", str(DEMO), "--start", "2024-11-01", "--end", "2024-12-31",
            "--bundle", str(synthetic_bundle), "--ma-days", "120",
        ])
        assert result.exit_code == 3, result.output
        assert "参数无法执行" in result.output
