"""高手经验蒸馏:交割单解析、反推、言行交叉验证与规则转化。"""
from __future__ import annotations

import pytest

from aquant.evolution.distillation import (
    cross_validate, distill_expert, infer_profile, parse_trades,
    profile_to_selection_config,
)

TRADES = [
    {"日期": "2024-01-02", "代码": "000001.XSHE", "方向": "买入", "数量": 100,
     "价格": 10, "行业": "银行", "市值": 2e11, "PE": 8},
    {"日期": "2024-01-10", "代码": "600519.XSHG", "方向": "买入", "数量": 10,
     "价格": 1500, "行业": "食品饮料", "市值": 1.9e12, "PE": 30},
    {"日期": "2024-02-01", "代码": "000001.XSHE", "方向": "卖出", "数量": 100, "价格": 11},
]


def test_parse_trades_accepts_chinese_columns_and_skips_bad_rows():
    rows = TRADES + [{"日期": "bad", "代码": ""}]
    trades = parse_trades(rows)
    assert len(trades) == 3
    assert trades[0].is_buy is True
    assert trades[-1].is_buy is False
    assert trades[0].industry == "银行"


def test_infer_profile_counts_and_holding_period():
    profile = infer_profile(parse_trades(TRADES), "单票上限 10%,持有 20 天,偏好银行")
    assert profile.buy_count == 2 and profile.sell_count == 1
    assert profile.industries["银行"] == pytest.approx(0.5)
    assert profile.avg_holding_days == pytest.approx(30.0)
    assert profile.avg_pe == pytest.approx(19.0)
    assert profile.text_rules.get("stop_loss") is None
    assert profile.text_rules["max_single_weight"] == pytest.approx(0.10)
    assert "银行" in profile.text_industries


def test_cross_validate_detects_words_deeds_gap():
    profile = infer_profile(parse_trades(TRADES), "单票上限 10%,持有 20 天,偏好银行")
    result = cross_validate(profile, parse_trades(TRADES))
    assert any("单票" in item for item in result["inconsistencies"])
    assert 0 <= result["consistency"] <= 1
    assert any(c["rule"] == "行业偏好" and c["passed"] for c in result["checks"])


def test_profile_to_config_maps_to_selection_fragment():
    profile = infer_profile(parse_trades(TRADES), "单票上限 10%,止损 5%")
    config = profile_to_selection_config(profile)
    assert set(config["industry"]["focus"]) == {"银行", "食品饮料"}
    assert config["allocation"]["tier_per_name_max"]["stable"] <= 0.08
    assert config["risk"]["stop_loss"] == pytest.approx(0.05)


def test_distill_expert_end_to_end_with_backtest_verification():
    result = distill_expert(TRADES, "单票上限 20%,持有 30 天,偏好银行", name="示例高手")
    assert result["name"] == "示例高手" and result["trade_count"] == 3
    assert result["verification"] == "pending_backtest"
    verified = distill_expert(
        TRADES, "单票上限 20%", backtest={"metrics": {"sharpe": 1.2, "total_returns": 0.1}}
    )
    assert verified["verification"]["passed"] is True
