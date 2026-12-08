"""分层投研多智能体(独立于代码生成的 Editor→Validator→Backtest→Review 工具链)。

六大角色:协调 / 行业研判 / 基本面 / 估值定价 / 交易风控 / 复盘进化。
所有角色输出同一套「评分 + 核心依据 + 风险提示」结构化 JSON,禁止自由文本,
便于决策追溯与分歧仲裁。默认实现是确定性的规则打分,不需要平台 LLM;
接入 LLM 时只需让模型产出同 schema 的 JSON,再由 contract 校验。
"""
from aquant.agents.investment.contracts import InvestmentDecision, validate_decision
from aquant.agents.investment.orchestrator import run_investment_decision
from aquant.agents.investment.roles import (
    CoordinatorAgent, FundamentalAgent, IndustryAgent, ReviewEvolutionAgent,
    TradingRiskAgent, ValuationAgent,
)

__all__ = [
    "InvestmentDecision", "validate_decision", "run_investment_decision",
    "CoordinatorAgent", "IndustryAgent", "FundamentalAgent", "ValuationAgent",
    "TradingRiskAgent", "ReviewEvolutionAgent",
]
