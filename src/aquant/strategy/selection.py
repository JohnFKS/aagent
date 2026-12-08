"""四步选股组件:行业景气 → 公司质地 → 估值安全 → 择时仓位。

设计约束(与平台主线一致):
- 纯函数、无 I/O、无墙钟时间、不访问外部数据,可在策略子进程内安全调用;
- 所有权重/阈值来自配置,默认配置可按 YAML 覆盖,组件可独立替换;
- 未授权外部数据时,调用方可用 bundle 行情代理特征(如价格动量),
  授权后由数据适配器填充同一套特征字段,计算口径不变;
- 最终权重交给 ``strategy.allocation.three_tier_allocate``,单票上限与档位区间
  由那里统一把关,本模块不重复实现仓位约束。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from aquant.strategy.allocation import three_tier_allocate

__all__ = [
    "DEFAULT_SELECTION_CONFIG", "merge_selection_config", "score_metric",
    "score_industry", "tier_of", "screen_company", "score_valuation",
    "timing_ok", "run_selection", "SelectionResult",
]


DEFAULT_SELECTION_CONFIG: dict[str, Any] = {
    "industry": {
        "weights": {
            "momentum": 0.30, "policy": 0.30,
            "profit_growth": 0.25, "capital_flow": 0.15,
        },
        "thresholds": {
            "potential_policy": 0.70,
            "potential_growth_max": 0.50,
            "growth_momentum": 0.60,
            "growth_profit": 0.60,
        },
    },
    "company": {
        "weights": {
            "roe": 0.30, "gross_margin": 0.20,
            "revenue_growth": 0.30, "cashflow_quality": 0.20,
        },
        "risk_veto": ["ST", "退市", "处罚", "财务异常", "质押"],
        "min_score": 0.50,
    },
    "valuation": {
        "methods": {
            "stable": ["pe_pct", "pb_pct"],
            "growth": ["peg"],
            "potential": ["ps_pct"],
        },
        "max_pct": 0.80,
        "max_peg": 2.50,
    },
    "timing": {
        "ma_window": 20,
        "volume_ratio_min": 0.80,
        "rsi_max": 75.0,
    },
    "allocation": {
        "total": 0.95,
        "tier_weights": None,
    },
}


def merge_selection_config(override: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """一层深合并:只覆盖给出的分组,分组内缺省键保留默认值。"""
    merged: dict[str, Any] = {k: dict(v) if isinstance(v, dict) else v
                              for k, v in DEFAULT_SELECTION_CONFIG.items()}
    for key, value in (override or {}).items():
        if key not in merged:
            merged[key] = value
        elif isinstance(merged[key], dict) and isinstance(value, Mapping):
            merged[key] = {**merged[key], **dict(value)}
        else:
            merged[key] = value
    return merged


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _linear(value: float, low: float, high: float) -> float:
    """[low, high] 线性映射到 [0,1];high == low 时返回 1.0。"""
    if high == low:
        return 1.0
    return _clamp((value - low) / (high - low))


def score_metric(name: str, value: Any) -> float | None:
    """单指标归一化到 [0,1],越大越优。非法/缺失返回 None(不伪造 0)。

    口径公开可手算:比例类直接截断,ROE/毛利率用公开区间线性映射,
    估值分位取 1 - 分位(低估值更安全),PEG 按 3 为上限映射。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    if name in ("momentum", "policy", "profit_growth", "capital_flow", "cashflow_quality"):
        return _clamp(v)
    if name == "roe":
        return _linear(v, 0.05, 0.20)
    if name == "gross_margin":
        return _linear(v, 0.10, 0.50)
    if name == "revenue_growth":
        return _linear(v, 0.0, 0.30)
    if name in ("pe_pct", "pb_pct", "ps_pct"):
        return 1.0 - _clamp(v)
    if name == "peg":
        return _clamp(1.0 - v / 3.0)
    return _clamp(v)


def _weighted_score(features: Mapping[str, Any], weights: Mapping[str, Any]) -> tuple[float, int]:
    """只对可用指标求加权均值;全部缺失返回中性 0.5 且计数为 0。"""
    total = 0.0
    weight_sum = 0.0
    count = 0
    for name, weight in weights.items():
        try:
            w = float(weight)
        except (TypeError, ValueError):
            continue
        if w <= 0:
            continue
        value = score_metric(name, features.get(name))
        if value is None:
            continue
        total += value * w
        weight_sum += w
        count += 1
    if weight_sum == 0:
        return 0.5, 0
    return total / weight_sum, count


def score_industry(features: Mapping[str, Any], config: Mapping[str, Any]) -> float:
    """行业景气综合评分:政策/技术突破 + 盈利增速 + 资金流 + 动量。"""
    weights = (config.get("industry") or {}).get("weights") or {}
    score, _ = _weighted_score(features, weights)
    return round(score, 10)


def tier_of(features: Mapping[str, Any], config: Mapping[str, Any]) -> str:
    """三档标签:潜力(预期差)/成长(景气兑现)/稳健(格局稳定)。"""
    th = (config.get("industry") or {}).get("thresholds") or {}
    policy = float(features.get("policy") or 0.0)
    growth = float(features.get("profit_growth") or 0.0)
    momentum = float(features.get("momentum") or 0.0)
    if policy >= float(th.get("potential_policy", 0.70)) and \
            growth <= float(th.get("potential_growth_max", 0.50)):
        return "potential"
    if growth >= float(th.get("growth_profit", 0.60)) or \
            momentum >= float(th.get("growth_momentum", 0.60)):
        return "growth"
    return "stable"


def screen_company(
    features: Mapping[str, Any], config: Mapping[str, Any],
) -> tuple[bool, float, list[str]]:
    """先风险一票否决,再按质地评分排序。返回 (通过, 评分, 原因)。"""
    cfg = config.get("company") or {}
    flags = features.get("risk_flags") or ()
    if isinstance(flags, str):
        flags = [flags]
    veto = [str(f) for f in flags if str(f) in set(cfg.get("risk_veto") or [])]
    score, count = _weighted_score(features, cfg.get("weights") or {})
    reasons: list[str] = []
    if veto:
        reasons.append("风险排雷:" + ",".join(veto))
    if count == 0:
        reasons.append("公司质地指标全部缺失,按中性分处理")
    min_score = float(cfg.get("min_score", 0.50))
    passed = not veto and score >= min_score
    if passed and not reasons:
        reasons.append("质地评分达标且未触发风险否决")
    if not passed and score < min_score and not veto:
        reasons.append(f"质地评分 {score:.2f} 低于下限 {min_score:.2f}")
    return passed, round(score, 10), reasons


def score_valuation(
    features: Mapping[str, Any], tier: str, config: Mapping[str, Any],
) -> tuple[float, bool, list[str]]:
    """差异化估值:稳健用 PE/PB 分位,成长用 PEG,潜力用 PS/管线分位。"""
    cfg = config.get("valuation") or {}
    keys = (cfg.get("methods") or {}).get(tier) or ["pe_pct"]
    values = [score_metric(k, features.get(k)) for k in keys]
    values = [v for v in values if v is not None]
    score = sum(values) / len(values) if values else 0.5
    reasons: list[str] = []
    if tier == "stable":
        pct = max((float(features.get(k) or 0.0) for k in ("pe_pct", "pb_pct")), default=0.0)
        passed = pct <= float(cfg.get("max_pct", 0.80))
        reasons.append(f"稳健池 PE/PB 最高分位 {pct:.1%} ≤ 上限 {float(cfg.get('max_pct', 0.80)):.1%}")
    elif tier == "growth":
        peg = float(features.get("peg") or 0.0)
        passed = peg <= float(cfg.get("max_peg", 2.50))
        reasons.append(f"成长池 PEG {peg:.2f} ≤ 上限 {float(cfg.get('max_peg', 2.50)):.2f}")
    else:
        pct = float(features.get("ps_pct") or 0.0)
        passed = pct <= float(cfg.get("max_pct", 0.80))
        reasons.append(f"潜力池 PS 分位 {pct:.1%} ≤ 上限 {float(cfg.get('max_pct', 0.80)):.1%}")
    return round(score, 10), bool(passed), reasons


def timing_ok(features: Mapping[str, Any], config: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """纯日频择时:收盘信号,次日开盘执行由策略下单规则负责。

    显式 ``timing_ok=False`` 可一票否决(如 history_bars 历史不足);
    其余指标缺失按中性通过,不因为数据未授权而误杀全部标的。
    """
    if "timing_ok" in features:
        flag = bool(features.get("timing_ok"))
        return flag, ["显式择时裁决:" + ("通过" if flag else "否决")]
    cfg = config.get("timing") or {}
    reasons: list[str] = []
    ma = features.get("ma_signal")
    if ma is not None:
        if float(ma) <= 0:
            return False, ["收盘未站上均线"]
        reasons.append("收盘站上均线")
    vr = features.get("volume_ratio")
    if vr is not None:
        if float(vr) < float(cfg.get("volume_ratio_min", 0.80)):
            return False, [f"量能比 {float(vr):.2f} 低于 {float(cfg.get('volume_ratio_min', 0.80)):.2f}"]
        reasons.append("量能配合")
    rsi = features.get("rsi")
    if rsi is not None:
        if float(rsi) > float(cfg.get("rsi_max", 75.0)):
            return False, [f"RSI {float(rsi):.1f} 超买阈值"]
        reasons.append("RSI 未超买")
    if not reasons:
        reasons.append("择时指标缺失,按中性通过")
    return True, reasons


@dataclass
class SelectionResult:
    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    pools: dict[str, list[str]] = field(default_factory=dict)
    allocation: dict[str, Any] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "decisions": self.decisions,
            "pools": self.pools,
            "allocation": self.allocation,
        }


def run_selection(
    features: Mapping[str, Mapping[str, Any]],
    config: Mapping[str, Any] | None = None,
) -> SelectionResult:
    """执行四步选股,产出三档标的池与最终权重。"""
    cfg = merge_selection_config(config)
    decisions: dict[str, dict[str, Any]] = {}
    pools: dict[str, list[str]] = {"stable": [], "growth": [], "potential": []}
    for oid in sorted(features):
        raw = features.get(oid) or {}
        industry_score = score_industry(raw, cfg)
        tier = tier_of(raw, cfg)
        company_pass, company_score, company_reasons = screen_company(raw, cfg)
        valuation_score, valuation_pass, valuation_reasons = score_valuation(raw, tier, cfg)
        timing_pass, timing_reasons = timing_ok(raw, cfg)
        passed = company_pass and valuation_pass and timing_pass
        decisions[oid] = {
            "tier": tier,
            "industry_score": industry_score,
            "company_score": company_score,
            "valuation_score": valuation_score,
            "company_pass": company_pass,
            "valuation_pass": valuation_pass,
            "timing_pass": timing_pass,
            "passed": passed,
            "reasons": company_reasons + valuation_reasons + timing_reasons,
        }
        if passed:
            pools[tier].append(oid)
    alloc_cfg = cfg.get("allocation") or {}
    allocation = three_tier_allocate(
        pools,
        total=float(alloc_cfg.get("total", 0.95)),
        tier_weights=alloc_cfg.get("tier_weights"),
    )
    return SelectionResult(decisions=decisions, pools=pools, allocation=allocation, config=cfg)
