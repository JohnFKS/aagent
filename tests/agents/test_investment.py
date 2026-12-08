"""六角色投研 Agent 的结构化输出与仲裁测试。"""
from __future__ import annotations

import pytest

from aquant.agents.investment import (
    InvestmentDecision, run_investment_decision, validate_decision,
)
from aquant.agents.investment.roles import CoordinatorAgent, IndustryAgent

FEATURES = {
    "a": {
        "momentum": 0.8, "policy": 0.9, "profit_growth": 0.8, "capital_flow": 0.7,
        "roe": 0.3, "gross_margin": 0.9, "revenue_growth": 0.3, "cashflow_quality": 1.0,
        "peg": 1.0,
    },
    "b": {
        "momentum": 0.2, "policy": 0.2, "profit_growth": 0.2, "capital_flow": 0.2,
        "roe": 0.0, "gross_margin": 0.0, "revenue_growth": 0.0, "cashflow_quality": 0.0,
        "pe_pct": 0.95, "risk_flags": ["ST"],
    },
}


def test_decision_contract_rejects_free_text_and_bad_ranges():
    good = {"role": "x", "score": 0.5, "confidence": 0.5, "evidence": [], "risks": []}
    assert validate_decision(good).score == 0.5
    with pytest.raises(ValueError):
        validate_decision({"role": "x", "score": 1.2, "confidence": 0.5,
                           "evidence": [], "risks": []})
    with pytest.raises(ValueError):
        validate_decision({"role": "x", "score": 0.5, "confidence": 0.5,
                           "evidence": "自由文本", "risks": []})
    with pytest.raises(ValueError):
        validate_decision({"role": "x", "score": 0.5, "confidence": 0.5,
                           "evidence": [], "risks": [], "extra": 1})


def test_industry_agent_scores_and_tiers():
    decision = IndustryAgent().decide(FEATURES)
    assert decision.role == "行业研判"
    assert decision.payload["tiers"]["growth"] >= 1
    assert decision.evidence and all(isinstance(e, str) for e in decision.evidence)


def test_coordinator_detects_conflict_and_requests_backtest():
    decisions = {
        "industry": InvestmentDecision("行业研判", 0.95, 0.8, ("x",), ()),
        "fundamental": InvestmentDecision("基本面分析", 0.10, 0.8, ("y",), ()),
        "trading_risk": InvestmentDecision("交易风控", 0.50, 0.9, ("z",), ()),
    }
    decision = CoordinatorAgent().decide(decisions)
    assert decision.payload["conflict"] is True
    assert decision.payload["needs_backtest"] is True
    assert any("分歧" in r for r in decision.risks)


def test_backtest_arbitration_raises_confidence_and_appends_evidence():
    decisions = {
        "industry": InvestmentDecision("行业研判", 0.6, 0.6, ("x",), ()),
    }
    without = CoordinatorAgent().decide(decisions)
    with_bt = CoordinatorAgent().decide(
        decisions, backtest={"metrics": {"sharpe": 1.5, "total_returns": 0.2}}
    )
    assert with_bt.confidence > without.confidence
    assert with_bt.payload["arbitrated"] is True
    assert any("回测仲裁" in e for e in with_bt.evidence)


def test_orchestrator_returns_six_structured_decisions():
    result = run_investment_decision(FEATURES)
    assert set(result["decisions"]) == {
        "industry", "fundamental", "valuation", "trading_risk", "review_evolution",
    }
    assert set(result["final"]) == {"role", "score", "confidence", "evidence", "risks", "payload"}
    assert result["final"]["role"] == "投资总监"
    assert isinstance(result["target_weights"], dict)
