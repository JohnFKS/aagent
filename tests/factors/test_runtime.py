"""策略侧因子调用:默认配置、未知因子容错、Layer1 兼容性。"""

from __future__ import annotations

import pytest

from aquant.factors.registry import FactorRegistry
from aquant.factors.runtime import factor_value, factor_values
from aquant.validation.validator import validate_strategy

CLOSES = [10, 11, 12, 13, 14, 15]


def test_default_registry_factor():
    assert factor_value("ma5", CLOSES) == pytest.approx(13)
    assert factor_value("rsi14", CLOSES) is None  # 历史不足
    assert factor_value("not_a_factor", CLOSES) is None


def test_custom_registry_and_batch():
    reg = FactorRegistry.from_config({
        "enabled": {"ma3": {"type": "ma", "params": {"window": 3}}}
    })
    assert factor_value("ma3", CLOSES, registry=reg) == 14
    values = factor_values(["ma3", "missing"], CLOSES, registry=reg)
    assert values == {"ma3": 14, "missing": None}


def test_strategy_using_factor_passes_layer1():
    code = '''
from aquant.factors.runtime import factor_value

def init(context):
    context.symbol = "000001.XSHE"

def handle_bar(context, bar_dict):
    closes = history_bars(context.symbol, 5, "1d", "close")
    ma = factor_value("ma5", closes)
    if ma is not None and bar_dict[context.symbol].close > ma:
        order_shares(context.symbol, 100)
'''
    verdict = validate_strategy(code)
    assert verdict.error_count == 0, [f.message for f in verdict.findings if f.severity.value == "error"]
