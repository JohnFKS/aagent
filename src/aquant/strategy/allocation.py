"""三层仓位分配:稳健 / 成长 / 潜力,纯函数、无外部依赖。

与策略代码解耦:输入是三档标的池(按评分降序),输出是目标权重与调仓指令;
不碰 RQAlpha 下单接口,回测仍走原有四层校验。

口径:
- 目标档位权重取方案区间中值后归一化到 100%(45:35:15 → 47.37%:36.84%:15.79%);
- 档内等权,但受单票上限约束;因池子过小或上限绑定而未用的权重记为现金,
  **不强行挪到其它档位**,避免无意中放大风险敞口;
- 均用收盘信号,执行价由策略的 T+1 开盘成交规则决定(本模块不假设成交价)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

__all__ = ["TierSpec", "TIERS", "nominal_tier_weights", "three_tier_allocate", "validate_allocation"]


@dataclass(frozen=True)
class TierSpec:
    key: str
    label: str
    target: tuple[float, float]
    per_name_max: float


TIERS: dict[str, TierSpec] = {
    "stable": TierSpec("stable", "稳健仓", (0.40, 0.50), 0.08),
    "growth": TierSpec("growth", "成长仓", (0.30, 0.40), 0.06),
    "potential": TierSpec("potential", "潜力仓", (0.10, 0.20), 0.03),
}
TIER_ORDER = ("stable", "growth", "potential")


def nominal_tier_weights() -> dict[str, float]:
    """中值归一化:45/35/15 → 45/95、35/95、15/95,均落在方案区间内。"""
    mids = {key: sum(spec.target) / 2 for key, spec in TIERS.items()}
    total = sum(mids.values())
    return {key: value / total for key, value in mids.items()}


def _round(value: float) -> float:
    # 10 位小数:6 位会让多标的档位合计溢出 1e-6,被校验器误判为超仓
    return round(value, 10)


def three_tier_allocate(
    pools: Mapping[str, Sequence[str]],
    *,
    total: float = 1.0,
    current: Mapping[str, float] | None = None,
    rebalance: bool = False,
    tier_weights: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """按三档标的池生成目标权重;rebalance=True 时附调仓指令与换手率。

    ``tier_weights`` 可覆盖档位目标(须在方案区间内),用于月度动态再平衡。
    """
    if total <= 0:
        raise ValueError("total 必须为正数")
    nominal = nominal_tier_weights()
    weights = dict(nominal)
    if tier_weights:
        for key, value in tier_weights.items():
            if key not in TIERS:
                raise ValueError(f"未知档位:{key}")
            low, high = TIERS[key].target
            if not low <= float(value) <= high:
                raise ValueError(f"{key} 目标权重 {value} 超出 [{low}, {high}]")
            weights[key] = float(value)
    shares = dict(weights)  # 归一化后的相对份额,区间校验用
    weights = {key: value * total for key, value in shares.items()}

    tiers: dict[str, Any] = {}
    by_name: dict[str, float] = {}
    for key in TIER_ORDER:
        spec = TIERS[key]
        raw = pools.get(key) or []
        names = list(dict.fromkeys(str(n).strip() for n in raw if str(n).strip()))
        target = weights[key]
        capacity = len(names) * spec.per_name_max
        used = min(target, capacity)
        per_name = used / len(names) if names else 0.0
        holdings: dict[str, float] = {}
        for i, name in enumerate(names):
            # 最后一个标的吸收浮点残差,保证档内合计精确等于 used
            holdings[name] = _round(used - per_name * (len(names) - 1)) if i == len(names) - 1 \
                else _round(per_name)
        tiers[key] = {
            "label": spec.label,
            "names": names,
            "target_weight": _round(target),
            # 档位区间约束针对相对份额,不随 total 缩放(半仓时仍是 40~50%)
            "target_share": _round(shares[key]),
            "weight": _round(sum(holdings.values())),
            "per_name_max": spec.per_name_max,
            "cash_residual": _round(target - sum(holdings.values())),
        }
        by_name.update(holdings)

    allocated = _round(sum(by_name.values()))
    result: dict[str, Any] = {
        "tiers": tiers,
        "weights": by_name,
        "allocated": allocated,
        "cash": _round(total - allocated),
        "total": total,
    }
    if current is not None or rebalance:
        prev = {str(k): float(v) for k, v in (current or {}).items()}
        names = set(prev) | set(by_name)
        orders = {name: _round(by_name.get(name, 0.0) - prev.get(name, 0.0)) for name in sorted(names)}
        result["orders"] = orders
        result["turnover"] = _round(sum(abs(v) for v in orders.values()) / 2)
    result["violations"] = validate_allocation(result)
    return result


def validate_allocation(result: Mapping[str, Any]) -> list[str]:
    """校验硬约束:单票上限、档位目标区间(池子足够时)、总仓位不超限。"""
    violations: list[str] = []
    tiers = result.get("tiers") or {}
    weights = result.get("weights") or {}
    for key, spec in TIERS.items():
        tier = tiers.get(key) or {}
        for name, weight in weights.items():
            if name in (tier.get("names") or []) and float(weight) > spec.per_name_max + 1e-9:
                violations.append(f"{name} 超出 {spec.label} 单票上限 {spec.per_name_max:.1%}")
        names = tier.get("names") or []
        share = float(tier.get("target_share") or 0)
        lower, upper = spec.target
        if names and len(names) * spec.per_name_max >= share - 1e-9 and not lower <= share <= upper:
            violations.append(f"{spec.label} 目标份额 {share:.2%} 超出 [{lower:.0%}, {upper:.0%}]")
    total, allocated = float(result.get("total") or 0), float(result.get("allocated") or 0)
    if allocated > total + 1e-6:
        violations.append(f"总仓位 {allocated:.2%} 超过可用资金 {total:.2%}")
    return violations
