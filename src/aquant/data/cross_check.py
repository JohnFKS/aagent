"""回测前跨源价格交叉校验。

规则:先比价;若 raw close 或 hfq close 的最大相对偏差超过容差,则按覆盖度评分
(instrument 50% + 交易日 30% + 字段完整 20%)选择最全的源整段回测,绝不混源。
"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Mapping
import pandas as pd
from aquant.data.provider import BarSource, DAILY_COLUMNS
__all__ = ["choose_source", "CrossCheckReport", "SourceScore"]


@dataclass
class SourceScore:
    name: str
    instrument: float
    date: float
    field: float
    note: str = ""

    @property
    def total(self) -> float:
        return 0.5 * self.instrument + 0.3 * self.date + 0.2 * self.field

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "instrument": self.instrument,
                "date": self.date, "field": self.field,
                "total": round(self.total, 6), "note": self.note}


@dataclass
class CrossCheckReport:
    primary: str
    chosen: str
    tolerance: float
    used_fallback: bool
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    scores: dict[str, SourceScore] = field(default_factory=dict)
    # 无复权因子权限的源(如 120 积分 Tushare)只比真实价,不参与 hfq 比价
    factor_unavailable: dict[str, list[str]] = field(default_factory=dict)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "primary": self.primary, "chosen": self.chosen,
            "tolerance": self.tolerance, "used_fallback": self.used_fallback,
            "conflicts": self.conflicts,
            "scores": {k: v.to_dict() for k, v in self.scores.items()},
            "factor_unavailable": self.factor_unavailable,
            "reason": self.reason,
        }


def _frames(sources: Mapping[str, BarSource], oids: list[str]) -> dict[str, dict[str, pd.DataFrame]]:
    out: dict[str, dict[str, pd.DataFrame]] = {}
    for name, src in sources.items():
        out[name] = {}
        for oid in oids:
            try:
                df = src.daily_raw(oid)
                out[name][oid] = df if isinstance(df, pd.DataFrame) else pd.DataFrame()
            except Exception:
                out[name][oid] = pd.DataFrame()
    return out


def _score(name: str, src: BarSource, oids: list[str],
           frames: dict[str, pd.DataFrame],
           calendar: dict[str, set]) -> SourceScore:
    if not oids:
        return SourceScore(name, 0.0, 0.0, 0.0, "无标的")
    available = [o for o in oids if not frames.get(o, pd.DataFrame()).empty]
    instrument = len(available) / len(oids)
    date_ratios, field_ratios = [], []
    for oid in oids:
        df = frames.get(oid, pd.DataFrame())
        if df.empty:
            date_ratios.append(0.0)
            field_ratios.append(0.0)
            continue
        union = calendar.get(oid, set())
        date_ratios.append(len(set(df.index) & union) / len(union) if union else 1.0)
        cols = [c for c in DAILY_COLUMNS if c in df]
        field_ratios.append(float(df[cols].notna().all(axis=1).mean()) if cols else 0.0)
    date = sum(date_ratios) / len(oids)
    field_score = sum(field_ratios) / len(oids)
    return SourceScore(name, instrument, date, field_score)


def _hfq(src: BarSource, oid: str, df: pd.DataFrame) -> pd.Series | None:
    """取后复权价;源没有因子权限时返回 None,绝不用因子 1.0 假装复权价。"""
    try:
        factor = src.adjust_factor(oid)
    except Exception:
        return None
    factor = factor.reindex(df.index).ffill()
    if factor.isna().any():
        return None
    return df["close"] * factor


def _compare(sources: Mapping[str, BarSource], oids: list[str],
             frames: dict[str, dict[str, pd.DataFrame]],
             tolerance: float) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    names = list(sources)
    conflicts: list[dict[str, Any]] = []
    no_factor: dict[str, list[str]] = {name: [] for name in names}
    for i, left in enumerate(names):
        for right in names[i + 1:]:
            for oid in oids:
                a, b = frames[left][oid], frames[right][oid]
                if a.empty or b.empty:
                    continue
                common = a.index.intersection(b.index)
                if len(common) < 2:
                    continue
                aa, bb = a.loc[common], b.loc[common]
                raw = float(((aa["close"] - bb["close"]).abs() / bb["close"]).max())
                ha, hb = _hfq(sources[left], oid, aa), _hfq(sources[right], oid, bb)
                if ha is None:
                    no_factor[left].append(oid)
                if hb is None:
                    no_factor[right].append(oid)
                hfq = float(((ha - hb).abs() / hb).max()) if (ha is not None and hb is not None) else 0.0
                if max(raw, hfq) > tolerance:
                    conflicts.append({
                        "left": left, "right": right, "oid": oid,
                        "overlap_days": len(common),
                        "max_raw_diff": round(raw, 6),
                        "max_hfq_diff": round(hfq, 6) if (ha is not None and hb is not None) else None,
                    })
    return conflicts, {k: sorted(set(v)) for k, v in no_factor.items() if v}


def choose_source(sources: Mapping[str, BarSource], oids: list[str],
                  *, primary: str, tolerance: float = 0.005) -> tuple[str, CrossCheckReport]:
    if primary not in sources:
        raise ValueError(f"primary={primary} 不在 sources 中")
    data = _frames(sources, oids)
    calendar: dict[str, set] = {}
    for oid in oids:
        union: set = set()
        for name in sources:
            union |= set(data[name][oid].index)
        calendar[oid] = union
    scores = {
        name: _score(name, src, oids, data[name], calendar)
        for name, src in sources.items()
    }
    conflicts, factor_unavailable = _compare(sources, oids, data, tolerance)
    if conflicts:
        # 没有复权因子权限的源不能成为回测主力(否则复权价全错),只保留有因子的候选
        candidates = [s for s in scores.values() if not factor_unavailable.get(s.name)]
        if not candidates:
            candidates = list(scores.values())
        best = sorted(candidates, key=lambda s: (-s.total, s.name != primary))[0]
        report = CrossCheckReport(
            primary=primary, chosen=best.name, tolerance=tolerance,
            used_fallback=best.name != primary, conflicts=conflicts, scores=scores,
            factor_unavailable=factor_unavailable,
            reason=(f"跨源价格超差 {len(conflicts)} 处,按覆盖度评分改用 {best.name} "
                    f"(总分 {best.total:.4f}),整段回测只使用该源,不混源"),
        )
        return best.name, report
    report = CrossCheckReport(
        primary=primary, chosen=primary, tolerance=tolerance,
        used_fallback=False, conflicts=[], scores=scores,
        factor_unavailable=factor_unavailable,
        reason="跨源价格一致或未配置对比源,使用主力源"
    )
    return primary, report


def main(argv: list[str] | None = None) -> int:
    """命令行入口:``python -m aquant.data.cross_check``。

    两个源都通过 :mod:`aquant.data.sources` 注册表按名字构造,便于把
    "Tushare 主力 + Baostock 备份"或任意注册源交给同一套比价/选源逻辑。
    退出码:0 = 无冲突;1 = 有冲突或触发降级;2 = 参数/构造/校验错误。
    """
    import argparse
    import json
    import sys

    from aquant.data import sources as registry

    parser = argparse.ArgumentParser(
        prog="python -m aquant.data.cross_check",
        description="回测前跨源价格校验(真实价 + hfq 价),冲突时按覆盖度选源,整段不混源",
    )
    parser.add_argument("--a", required=True, help="对比源 A 的注册名(如 tushare)")
    parser.add_argument("--b", required=True, help="对比源 B 的注册名(如 baostock)")
    parser.add_argument("--primary", required=True, help="主力源名字(须为 --a/--b 之一)")
    parser.add_argument("--codes", required=True, help="逗号分隔的 order_book_id")
    parser.add_argument("--start", required=True, help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="结束日期 YYYY-MM-DD")
    parser.add_argument("--tolerance", type=float, default=0.005, help="最大相对偏差(默认 0.005)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 输出完整报告")
    args = parser.parse_args(argv)

    codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    if not codes:
        print("错误:--codes 不能为空", file=sys.stderr)
        return 2
    sources: dict[str, BarSource] = {}
    try:
        for name in (args.a, args.b):
            sources[name] = registry.make_source(
                name, codes=codes, start=args.start, end=args.end
            )
        chosen, report = choose_source(
            sources, codes, primary=args.primary, tolerance=args.tolerance
        )
    except Exception as exc:  # noqa: BLE001 - CLI 边界:任何错误都以退出码 2 呈现
        print(f"交叉校验失败:{exc}", file=sys.stderr)
        return 2
    finally:
        for src in sources.values():
            close = getattr(src, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    if args.as_json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"主力源={report.primary} 选用={chosen} 冲突={len(report.conflicts)} "
              f"降级={report.used_fallback}")
        print(report.reason)
    return 1 if (report.conflicts or report.used_fallback) else 0


if __name__ == "__main__":  # pragma: no cover - CLI 手工入口
    raise SystemExit(main())
