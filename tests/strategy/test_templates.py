"""YAML 模板 → 策略代码 → Layer 1 → 真实回测的闭环测试。"""
from __future__ import annotations

import pytest

from aquant.strategy.templates import (
    generate_and_validate, generate_strategy_code, load_template_config,
)

CONFIG = {
    "universe": ["000001.XSHE", "600519.XSHG"],
    "features": {
        "000001.XSHE": {"momentum": 0.5, "roe": 0.12, "pe_pct": 0.2},
        "600519.XSHG": {"momentum": 0.6, "roe": 0.3, "pe_pct": 0.5},
    },
    "allocation": {"total": 0.90},
}


def test_load_config_from_dict_and_yaml_text():
    assert load_template_config(CONFIG)["universe"] == CONFIG["universe"]
    import yaml

    text = yaml.safe_dump(CONFIG, allow_unicode=True)
    assert load_template_config(text)["universe"] == CONFIG["universe"]
    with pytest.raises(ValueError):
        load_template_config({"features": {}})


def test_generated_code_contains_platform_contract():
    code = generate_strategy_code(CONFIG)
    assert "from aquant.factors.runtime import factor_value" in code
    assert "from aquant.strategy.selection import run_selection" in code
    assert "def init(context):" in code and "def handle_bar(context, bar_dict):" in code
    assert "history_bars(" in code and "order_target_percent(" in code
    assert "context.universe" not in code


def test_generated_code_passes_layer1():
    result = generate_and_validate(CONFIG, start="2023-01-03", end="2024-06-28")
    assert result["passed"] is True
    assert result["verdict"]["error_count"] == 0


def test_generated_strategy_runs_in_rqalpha(synthetic_bundle_env):
    from aquant.runner.backtest import run_backtest

    code = generate_strategy_code(CONFIG)
    result = run_backtest(code, "2023-01-03", "2024-06-28", bundle_path=str(synthetic_bundle_env))
    assert result.summary is not None
    assert result.verdict is None or not result.verdict.has_error
    assert len(result.trades) >= 0  # rqalpha 返回 DataFrame,此处只断言结果可读
