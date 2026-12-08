"""四步选股组件的闭式单测:每个评分与约束都可手工复核。"""
from __future__ import annotations

import pytest

from aquant.strategy.selection import (
    merge_selection_config, run_selection, score_industry, score_metric,
    score_valuation, screen_company, tier_of, timing_ok,
)


def test_score_metric_public_transforms():
    assert score_metric("roe", 0.125) == pytest.approx(0.5)
    assert score_metric("gross_margin", 0.30) == pytest.approx(0.5)
    assert score_metric("pe_pct", 0.25) == pytest.approx(0.75)
    assert score_metric("peg", 1.5) == pytest.approx(0.5)
    assert score_metric("momentum", 2.0) == pytest.approx(1.0)
    assert score_metric("roe", None) is None
    assert score_metric("roe", float("nan")) is None


def test_score_industry_weighted_mean():
    cfg = merge_selection_config()
    features = {"momentum": 0.8, "policy": 0.6, "profit_growth": 0.4, "capital_flow": 0.2}
    expected = 0.8 * 0.30 + 0.6 * 0.30 + 0.4 * 0.25 + 0.2 * 0.15
    assert score_industry(features, cfg) == pytest.approx(expected)


def test_tier_assignment_three_buckets():
    cfg = merge_selection_config()
    assert tier_of({"policy": 0.9, "profit_growth": 0.3}, cfg) == "potential"
    assert tier_of({"profit_growth": 0.7}, cfg) == "growth"
    assert tier_of({"momentum": 0.65}, cfg) == "growth"
    assert tier_of({"profit_growth": 0.2, "momentum": 0.2}, cfg) == "stable"


def test_company_risk_veto_beats_high_score():
    cfg = merge_selection_config()
    good = {"roe": 0.30, "gross_margin": 0.9, "revenue_growth": 0.3, "cashflow_quality": 1.0}
    passed, score, reasons = screen_company(good, cfg)
    assert passed and score > 0.9 and reasons
    vetoed, _, reasons = screen_company({**good, "risk_flags": ["ST"]}, cfg)
    assert not vetoed and any("ST" in r for r in reasons)


def test_company_fail_reason_is_never_empty():
    cfg = merge_selection_config()
    passed, _, reasons = screen_company(
        {"roe": 0.0, "gross_margin": 0.0, "revenue_growth": 0.0, "cashflow_quality": 0.0}, cfg
    )
    assert not passed and reasons


def test_valuation_tier_specific_methods():
    cfg = merge_selection_config()
    stable = score_valuation({"pe_pct": 0.2, "pb_pct": 0.4}, "stable", cfg)
    growth = score_valuation({"peg": 1.5}, "growth", cfg)
    potential = score_valuation({"ps_pct": 0.1}, "potential", cfg)
    assert stable[0] == pytest.approx(0.7)
    assert growth[0] == pytest.approx(0.5)
    assert potential[1] is True
    assert score_valuation({"ps_pct": 0.95}, "potential", cfg)[1] is False


def test_timing_explicit_veto_and_neutral_default():
    cfg = merge_selection_config()
    assert timing_ok({"timing_ok": False}, cfg)[0] is False
    assert timing_ok({"ma_signal": 0.0}, cfg)[0] is False
    assert timing_ok({"ma_signal": 1.0, "volume_ratio": 0.5}, cfg)[0] is False
    assert timing_ok({"ma_signal": 1.0, "volume_ratio": 1.2, "rsi": 40}, cfg)[0] is True
    assert timing_ok({}, cfg)[0] is True


def test_run_selection_respects_single_name_caps():
    features = {
        "a": {"momentum": 0.7, "profit_growth": 0.8, "peg": 1.0, "roe": 0.3,
              "gross_margin": 0.9, "revenue_growth": 0.3, "cashflow_quality": 1.0},
        "b": {"momentum": 0.7, "profit_growth": 0.8, "peg": 1.2, "roe": 0.3,
              "gross_margin": 0.9, "revenue_growth": 0.3, "cashflow_quality": 1.0},
    }
    result = run_selection(features)
    assert result.pools["growth"] == ["a", "b"]
    assert result.allocation["allocated"] <= result.allocation["total"] + 1e-9
    assert not result.allocation["violations"]
    for oid in ("a", "b"):
        assert result.allocation["weights"][oid] <= 0.06 + 1e-9
