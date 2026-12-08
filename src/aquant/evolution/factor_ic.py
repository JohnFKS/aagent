"""因子有效性检验:横截面 IC / Rank IC / 胜率 / 衰减,纯函数可手算复核。

输入是 (日期, 标的, 因子值, 前瞻收益) 四元组;前瞻收益只作为**评估标签**,
绝不进入策略下单路径,与 Layer1「未来收益不得作下单依据」的禁令一致。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "FactorObservation", "FactorICReport", "pearson", "rank_values",
    "cross_sectional_ic", "evaluate_factor", "DEFAULT_IC_THRESHOLDS",
]


DEFAULT_IC_THRESHOLDS: dict[str, float] = {
    "ic_min": 0.02,
    "ir_min": 0.30,
    "positive_rate_min": 0.50,
    "min_dates": 6,
    "min_coverage": 0.30,
}


@dataclass(frozen=True)
class FactorObservation:
    date: str
    oid: str
    value: float | None
    forward_return: float | None
    value_lag1: float | None = None


@dataclass
class FactorICReport:
    factor: str
    n_dates: int = 0
    n_samples: int = 0
    coverage: float = 0.0
    ic: float | None = None
    rank_ic: float | None = None
    ir: float | None = None
    positive_rate: float | None = None
    ic_lag1: float | None = None
    decay: float | None = None
    status: str = "观察"
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor": self.factor,
            "n_dates": self.n_dates,
            "n_samples": self.n_samples,
            "coverage": round(self.coverage, 10),
            "ic": self.ic,
            "rank_ic": self.rank_ic,
            "ir": self.ir,
            "positive_rate": self.positive_rate,
            "ic_lag1": self.ic_lag1,
            "decay": self.decay,
            "status": self.status,
            "notes": list(self.notes),
        }


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """总体皮尔逊相关;样本 <3 或任一方差为 0 时返回 None。"""
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / len(xs)
    vx = sum((x - mx) ** 2 for x in xs) / len(xs)
    vy = sum((y - my) ** 2 for y in ys) / len(ys)
    if vx <= 0 or vy <= 0:
        return None
    return cov / math.sqrt(vx * vy)


def rank_values(values: Sequence[float]) -> list[float]:
    """平均秩:相同值取秩均值,从 1 开始。"""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        average = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = average
        i = j + 1
    return ranks


def cross_sectional_ic(
    values: Sequence[Any], returns: Sequence[Any], *, rank: bool = False,
) -> float | None:
    """单日横截面 IC:因子值与前瞻收益的相关系数。"""
    pairs = [
        (_finite(v), _finite(r)) for v, r in zip(values, returns)
    ]
    pairs = [(v, r) for v, r in pairs if v is not None and r is not None]
    if len(pairs) < 3:
        return None
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    if rank:
        xs, ys = rank_values(xs), rank_values(ys)
    return pearson(xs, ys)


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _std(values: Sequence[float]) -> float | None:
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def evaluate_factor(
    name: str,
    observations: Iterable[FactorObservation],
    thresholds: Mapping[str, float] | None = None,
) -> FactorICReport:
    """按日分组计算 IC/Rank IC,聚合为 IR、胜率与衰减比。"""
    th = {**DEFAULT_IC_THRESHOLDS, **dict(thresholds or {})}
    by_date: dict[str, list[FactorObservation]] = {}
    for obs in observations:
        by_date.setdefault(obs.date, []).append(obs)
    dates = sorted(by_date)
    ic_series: list[float] = []
    rank_series: list[float] = []
    lag_series: list[float] = []
    samples = 0
    usable = 0
    for date in dates:
        rows = by_date[date]
        samples += len(rows)
        usable += sum(1 for r in rows if r.value is not None and r.forward_return is not None)
        ic = cross_sectional_ic([r.value for r in rows], [r.forward_return for r in rows])
        rank_ic = cross_sectional_ic(
            [r.value for r in rows], [r.forward_return for r in rows], rank=True,
        )
        lag_ic = cross_sectional_ic([r.value_lag1 for r in rows], [r.forward_return for r in rows])
        if ic is not None:
            ic_series.append(ic)
        if rank_ic is not None:
            rank_series.append(rank_ic)
        if lag_ic is not None:
            lag_series.append(lag_ic)

    report = FactorICReport(
        factor=name,
        n_dates=len(dates),
        n_samples=samples,
        coverage=(usable / samples) if samples else 0.0,
        ic=_mean(ic_series),
        rank_ic=_mean(rank_series),
        positive_rate=(sum(1 for v in ic_series if v > 0) / len(ic_series)) if ic_series else None,
        ic_lag1=_mean(lag_series),
    )
    std = _std(ic_series)
    if report.ic is not None and std:
        report.ir = report.ic / std
    elif report.ic is not None and report.ic > 0:
        # 每日 IC 完全恒定(零波动)= 完美稳定,IR 记为 10.0 而非 None,
        # 避免把「稳定有效」误判为「样本不足」。
        report.ir = 10.0
    if report.ic not in (None, 0.0) and report.ic_lag1 is not None:
        report.decay = report.ic_lag1 / report.ic

    if not dates or report.coverage < float(th["min_coverage"]):
        report.status = "观察"
        report.notes.append("样本覆盖不足,继续观察")
    elif len(ic_series) < int(th["min_dates"]):
        report.status = "观察"
        report.notes.append("有效交易日不足,不做失效判定")
    elif report.ic is not None and report.ic < 0:
        report.status = "失效"
        report.notes.append("IC 均值为负,因子方向与市场相反")
    elif (
        report.ic is not None and report.ic >= float(th["ic_min"])
        and report.ir is not None and report.ir >= float(th["ir_min"])
        and report.positive_rate is not None
        and report.positive_rate >= float(th["positive_rate_min"])
    ):
        report.status = "有效"
    else:
        report.status = "观察"
        report.notes.append("IC/IR/胜率未同时达标,继续观察")
    if report.decay is not None and report.decay < 0.3:
        report.notes.append("滞后一期 IC 快速衰减,信号寿命短")
    return report
