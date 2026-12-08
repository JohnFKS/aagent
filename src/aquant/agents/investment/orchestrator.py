"""投研决策编排:行业先行 → 基本面/估值并行 → 风控 → 复盘 → 投资总监汇总。

并行只用于互不依赖的纯计算角色,状态不可变;任何角色输出都必须通过
InvestmentDecision 契约校验后才进入汇总,分歧由协调角色交给回测仲裁。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Mapping

from aquant.agents.investment.contracts import validate_decision
from aquant.agents.investment.roles import (
    CoordinatorAgent, FundamentalAgent, IndustryAgent, ReviewEvolutionAgent,
    TradingRiskAgent, ValuationAgent,
)
from aquant.strategy.selection import merge_selection_config

__all__ = ["run_investment_decision"]


def run_investment_decision(
    features: Mapping[str, Mapping[str, Any]],
    config: Mapping[str, Any] | None = None,
    *,
    review: Mapping[str, Any] | None = None,
    factor_reports: Mapping[str, Any] | None = None,
    backtest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """产出六角色结构化决策与最终投资建议(不触发任何交易)。"""
    cfg = merge_selection_config(config)
    industry = validate_decision(IndustryAgent().decide(features, cfg))

    with ThreadPoolExecutor(max_workers=2) as executor:
        fundamental_future = executor.submit(FundamentalAgent().decide, features, cfg)
        valuation_future = executor.submit(ValuationAgent().decide, features, cfg)
        fundamental = validate_decision(fundamental_future.result())
        valuation = validate_decision(valuation_future.result())

    risk = validate_decision(TradingRiskAgent().decide(features, cfg))
    evolution = validate_decision(ReviewEvolutionAgent().decide(review, factor_reports))
    decisions = {
        "industry": industry,
        "fundamental": fundamental,
        "valuation": valuation,
        "trading_risk": risk,
        "review_evolution": evolution,
    }
    final = validate_decision(
        CoordinatorAgent().decide(decisions, cfg, backtest=backtest)
    )
    return {
        "decisions": {key: decision.to_dict() for key, decision in decisions.items()},
        "final": final.to_dict(),
        "needs_backtest": bool(final.payload.get("needs_backtest")),
        "target_weights": dict(final.payload.get("target_weights") or {}),
        "recommendation": final.payload.get("recommendation"),
    }
