"""六大投研角色的确定性实现(纯函数,不依赖 LLM 与外部数据)。

每个角色只负责自己的证据域,输出统一 InvestmentDecision;协调角色按权重汇总,
结论分歧超过阈值时要求回测仲裁。接入 LLM 时可替换 decide(),但输出必须过契约校验。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections import Counter
from typing import Any, Mapping

from aquant.agents.investment.contracts import InvestmentDecision
from aquant.strategy.selection import (
    merge_selection_config, run_selection, score_industry, score_valuation,
    screen_company, tier_of,
)

__all__ = [
    "InvestmentAgent", "IndustryAgent", "FundamentalAgent", "ValuationAgent",
    "TradingRiskAgent", "ReviewEvolutionAgent", "CoordinatorAgent",
    "DEFAULT_AGENT_WEIGHTS",
]


DEFAULT_AGENT_WEIGHTS: dict[str, float] = {
    "industry": 0.25,
    "fundamental": 0.25,
    "valuation": 0.20,
    "trading_risk": 0.20,
    "review_evolution": 0.10,
}


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.5


def _coverage(features: Mapping[str, Mapping[str, Any]], keys: tuple[str, ...]) -> float:
    total = len(features)
    if not total:
        return 0.0
    hits = sum(
        1 for f in features.values()
        if any(f.get(k) is not None for k in keys)
    )
    return hits / total


class InvestmentAgent(ABC):
    role: str = ""

    @abstractmethod
    def decide(self, *args: Any, **kwargs: Any) -> InvestmentDecision:
        """输出结构化决策,不得返回自由文本。"""


class IndustryAgent(InvestmentAgent):
    role = "行业研判"

    def decide(
        self,
        features: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any] | None = None,
    ) -> InvestmentDecision:
        cfg = merge_selection_config(config)
        scores: dict[str, float] = {}
        tiers: dict[str, str] = {}
        for oid, raw in features.items():
            scores[oid] = score_industry(raw, cfg)
            tiers[oid] = tier_of(raw, cfg)
        coverage = _coverage(features, ("momentum", "policy", "profit_growth", "capital_flow"))
        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        evidence = [f"{oid} 行业景气 {score:.2f}({tiers[oid]}池)" for oid, score in ranked[:3]]
        risks: list[str] = []
        if coverage < 1.0:
            risks.append(f"行业特征覆盖率 {coverage:.0%},未授权数据的标的按中性分处理")
        if not features:
            risks.append("未提供标的池")
        counts = Counter(tiers.values())
        return InvestmentDecision(
            role=self.role,
            score=_mean(list(scores.values())),
            confidence=round(0.30 + 0.55 * coverage, 10),
            evidence=tuple(evidence),
            risks=tuple(risks),
            payload={"tiers": dict(counts), "scores": scores, "labels": tiers},
        )


class FundamentalAgent(InvestmentAgent):
    role = "基本面分析"

    def decide(
        self,
        features: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any] | None = None,
    ) -> InvestmentDecision:
        cfg = merge_selection_config(config)
        results: dict[str, dict[str, Any]] = {}
        for oid, raw in features.items():
            passed, score, reasons = screen_company(raw, cfg)
            results[oid] = {"passed": passed, "score": score, "reasons": reasons}
        coverage = _coverage(features, ("roe", "gross_margin", "revenue_growth", "cashflow_quality"))
        vetoed = [oid for oid, item in results.items() if not item["passed"]]
        ranked = sorted(results.items(), key=lambda item: item[1]["score"], reverse=True)
        evidence = [
            f"{oid} 质地 {item['score']:.2f}:{item['reasons'][0]}"
            for oid, item in ranked[:3]
        ]
        risks = [f"{oid} 命中风险否决" for oid in vetoed[:5]]
        if coverage < 1.0:
            risks.append(f"财务特征覆盖率 {coverage:.0%},缺项按中性分处理")
        return InvestmentDecision(
            role=self.role,
            score=_mean([item["score"] for item in results.values()]),
            confidence=round(0.30 + 0.55 * coverage, 10),
            evidence=tuple(evidence),
            risks=tuple(risks),
            payload={"results": results, "vetoed": vetoed},
        )


class ValuationAgent(InvestmentAgent):
    role = "估值定价"

    def decide(
        self,
        features: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any] | None = None,
    ) -> InvestmentDecision:
        cfg = merge_selection_config(config)
        results: dict[str, dict[str, Any]] = {}
        for oid, raw in features.items():
            tier = tier_of(raw, cfg)
            score, passed, reasons = score_valuation(raw, tier, cfg)
            results[oid] = {"tier": tier, "score": score, "passed": passed, "reasons": reasons}
        coverage = _coverage(features, ("pe_pct", "pb_pct", "ps_pct", "peg"))
        risks = [
            f"{oid} 估值超阈值({item['tier']}池)" for oid, item in results.items()
            if not item["passed"]
        ][:5]
        if coverage < 1.0:
            risks.append(f"估值特征覆盖率 {coverage:.0%},未授权估值源时按中性分处理")
        ranked = sorted(results.items(), key=lambda item: item[1]["score"], reverse=True)
        evidence = [
            f"{oid} {item['tier']}池安全边际 {item['score']:.2f}" for oid, item in ranked[:3]
        ]
        return InvestmentDecision(
            role=self.role,
            score=_mean([item["score"] for item in results.values()]),
            confidence=round(0.30 + 0.55 * coverage, 10),
            evidence=tuple(evidence),
            risks=tuple(risks),
            payload={"results": results},
        )


class TradingRiskAgent(InvestmentAgent):
    role = "交易风控"

    def decide(
        self,
        features: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any] | None = None,
    ) -> InvestmentDecision:
        cfg = merge_selection_config(config)
        plan = run_selection(features, cfg)
        alloc = plan.allocation
        total = float(alloc.get("total") or 1.0)
        allocated = float(alloc.get("allocated") or 0.0)
        score = allocated / total if total > 0 else 0.0
        tiers = alloc.get("tiers") or {}
        evidence = [
            f"{key} {item['label']} 目标 {item['target_share']:.1%} 实配 {item['weight']:.1%}"
            for key, item in tiers.items()
        ]
        evidence.append(f"总仓位 {allocated / total:.1%},现金 {alloc.get('cash', 0):.1%}")
        risks = [str(v) for v in (alloc.get("violations") or [])]
        if alloc.get("cash", 0) and allocated < total * 0.5:
            risks.append("可用资金过半未配置:标的池不足或筛选阈值过严")
        return InvestmentDecision(
            role=self.role,
            score=round(min(1.0, max(0.0, score)), 10),
            confidence=0.90,
            evidence=tuple(evidence),
            risks=tuple(risks),
            payload={
                "pools": plan.pools,
                "weights": alloc.get("weights") or {},
                "allocation": alloc,
            },
        )


class ReviewEvolutionAgent(InvestmentAgent):
    role = "复盘进化"

    def decide(
        self,
        review: Mapping[str, Any] | None = None,
        factor_reports: Mapping[str, Any] | None = None,
    ) -> InvestmentDecision:
        if not review:
            return InvestmentDecision(
                role=self.role, score=0.5, confidence=0.20,
                evidence=("未提供今日复盘产物,按中性处理",),
                risks=("复盘链路未运行,建议先执行 /api/evolution/review",),
                payload={"review_id": None},
            )
        findings = review.get("findings") or []
        actions = review.get("actions") or []
        severe = [
            f for f in findings
            if str(f.get("severity", "")).lower() in ("high", "error", "fail")
        ]
        score = max(0.0, 1.0 - 0.12 * len(severe))
        evidence = [str(f.get("text") or f) for f in findings[:5]]
        risks = [str(a.get("text") or a) for a in actions[:5]]
        flags = [name for name, report in (factor_reports or {}).items()
                 if str((report or {}).get("status") or "") in ("失效", "observe", "reject")]
        if flags:
            risks.append("因子失效候选:" + ",".join(flags))
        return InvestmentDecision(
            role=self.role,
            score=round(score, 10),
            confidence=0.75,
            evidence=tuple(evidence),
            risks=tuple(risks),
            payload={"review_id": review.get("id"), "factor_flags": flags},
        )


class CoordinatorAgent(InvestmentAgent):
    role = "投资总监"

    def decide(
        self,
        decisions: Mapping[str, InvestmentDecision],
        config: Mapping[str, Any] | None = None,
        *,
        backtest: Mapping[str, Any] | None = None,
    ) -> InvestmentDecision:
        cfg = merge_selection_config(config)
        weights = dict(DEFAULT_AGENT_WEIGHTS)
        weights.update({str(k): float(v) for k, v in (cfg.get("agent_weights") or {}).items()})
        usable = {k: v for k, v in decisions.items() if k in weights}
        if not usable:
            raise ValueError("协调 Agent 至少需要一份子 Agent 决策")
        total_weight = sum(weights[k] for k in usable)
        score = sum(weights[k] * decision.score for k, decision in usable.items()) / total_weight
        values = [d.score for d in usable.values()]
        conflict = max(values) - min(values) > 0.30
        confidence = _mean([d.confidence for d in usable.values()])
        if conflict:
            confidence *= 0.70
        evidence = [f"{d.role} 评分 {d.score:.2f}" for d in usable.values()]
        risks: list[str] = []
        if conflict:
            risks.append("角色结论分歧超过 0.30,需回测仲裁后再执行")
        if backtest:
            metrics = backtest.get("metrics") or backtest
            sharpe = metrics.get("sharpe")
            ret = metrics.get("total_returns")
            evidence.append(
                f"回测仲裁:夏普 {sharpe if sharpe is not None else 'N/A'},"
                f"总收益 {ret if ret is not None else 'N/A'}"
            )
            confidence = min(1.0, confidence + 0.10)
            if isinstance(sharpe, (int, float)) and float(sharpe) < 0:
                risks.append("回测夏普为负,结论不得直接执行")
        recommendation = "增持" if score >= 0.70 and not conflict else \
            "观察" if score >= 0.50 else "减持"
        risk_decision = usable.get("trading_risk")
        return InvestmentDecision(
            role=self.role,
            score=round(score, 10),
            confidence=round(confidence, 10),
            evidence=tuple(evidence),
            risks=tuple(risks),
            payload={
                "recommendation": recommendation,
                "needs_backtest": bool(conflict or backtest is None),
                "conflict": conflict,
                "target_weights": (risk_decision.payload.get("weights") if risk_decision else {}) or {},
                "arbitrated": backtest is not None,
            },
        )
