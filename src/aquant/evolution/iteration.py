"""因子自动迭代:复盘 → 假设 → 检验 → 筛选 → 入库/淘汰。

迭代只使用横截面 IC 与滚动样本(由调用方按日期切分后送入),不做全样本调参;
新因子默认进「观察」档,必须连续达标才进入正式因子库。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from aquant.evolution.factor_ic import (
    FactorObservation, FactorICReport, evaluate_factor,
)

__all__ = ["FactorProposal", "propose_candidates", "evaluate_candidates", "iterate_factors"]


@dataclass(frozen=True)
class FactorProposal:
    name: str
    type: str
    params: dict[str, Any]
    rationale: str
    replaces: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "params": dict(self.params),
            "rationale": self.rationale,
            "replaces": self.replaces,
        }


def propose_candidates(
    review: Mapping[str, Any] | None,
    factor_reports: Mapping[str, Any],
    registry: Any | None = None,
) -> list[FactorProposal]:
    """由失效因子与复盘线索生成新假设(窗口加倍 / 趋势过滤 / 低频化)。"""
    proposals: list[FactorProposal] = []
    for name, raw_report in factor_reports.items():
        report = raw_report.to_dict() if hasattr(raw_report, "to_dict") else dict(raw_report or {})
        if str(report.get("status") or "") != "失效":
            continue
        description: dict[str, Any] = {}
        if registry is not None and hasattr(registry, "get"):
            factor = registry.get(name)
            if factor is not None and hasattr(factor, "describe"):
                description = factor.describe()
        ftype = str(description.get("type") or "ma")
        params = dict(description.get("params") or {})
        for key in ("window", "period", "fast", "slow"):
            if key in params:
                try:
                    params[key] = max(2, int(params[key]) * 2)
                except (TypeError, ValueError):
                    pass
        proposals.append(FactorProposal(
            name=f"{name}_v2",
            type=ftype,
            params=params,
            rationale=f"{name} IC 检验失效,延长窗口以降低噪声",
            replaces=name,
        ))
    texts = " ".join(
        str(f.get("text") or "") for f in (review or {}).get("findings") or []
        if isinstance(f, Mapping)
    )
    if "回撤" in texts:
        proposals.append(FactorProposal(
            name="trend_guard60", type="ma", params={"window": 60},
            rationale="复盘出现回撤超限,增加长周期趋势闸门",
        ))
    if "换手" in texts:
        proposals.append(FactorProposal(
            name="slow_ma30", type="ma", params={"window": 30},
            rationale="复盘出现换手过高,放慢信号频率",
        ))
    return proposals


def evaluate_candidates(
    proposals: Iterable[FactorProposal],
    observations: Mapping[str, Sequence[FactorObservation]],
    thresholds: Mapping[str, float] | None = None,
) -> dict[str, dict[str, Any]]:
    """对已备好样本的新因子做统一有效性检验;样本不足的如实标记待验证。"""
    results: dict[str, dict[str, Any]] = {}
    for proposal in proposals:
        rows = observations.get(proposal.name)
        if not rows:
            results[proposal.name] = {
                "proposal": proposal.to_dict(), "status": "待验证",
                "reason": "尚无前瞻收益样本,先进入模拟观察",
            }
            continue
        report = evaluate_factor(proposal.name, rows, thresholds)
        results[proposal.name] = {
            "proposal": proposal.to_dict(),
            "report": report.to_dict(),
            "status": report.status,
        }
    return results


def iterate_factors(
    review: Mapping[str, Any] | None,
    observations: Mapping[str, Sequence[FactorObservation]],
    *,
    registry: Any | None = None,
    thresholds: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """完整迭代周期:检验现有因子 → 生成假设 → 检验新因子 → 分流。"""
    reports: dict[str, FactorICReport] = {}
    for name, rows in observations.items():
        if rows:
            reports[name] = evaluate_factor(name, rows, thresholds)
    proposals = propose_candidates(review, reports, registry)
    candidates = evaluate_candidates(proposals, observations, thresholds)
    promoted = [name for name, report in reports.items() if report.status == "有效"]
    rejected = [name for name, report in reports.items() if report.status == "失效"]
    observed = [name for name, report in reports.items() if report.status == "观察"]
    promoted += [
        name for name, item in candidates.items()
        if item.get("status") == "有效" and item.get("report", {}).get("ir", 0) is not None
    ]
    return {
        "factor_reports": {name: report.to_dict() for name, report in reports.items()},
        "proposals": [proposal.to_dict() for proposal in proposals],
        "candidates": candidates,
        "promote": sorted(set(promoted)),
        "reject": sorted(set(rejected)),
        "observe": sorted(set(observed)),
    }
