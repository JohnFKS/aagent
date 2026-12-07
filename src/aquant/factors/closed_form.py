"""因子口径闭式自检:手算期望 vs 因子输出,外加 PIT 未来函数回归。

与回测准确性自检同一风格:纯本地、确定性、退出码可用于 CI。
运行:python -m aquant.factors.closed_form
"""
from __future__ import annotations

from typing import Any

from aquant.factors.base import FactorInput
from aquant.factors.technical import (
    MACDFactor, MAFactor, RSIFactor, RelativeStrengthFactor,
    VolatilityFactor, VolumeRatioFactor, ema,
)

__all__ = ["run_factor_checks"]


def _check(
    checks: list[dict[str, Any]], name: str, expected: float, actual: float | None,
    tol: float = 1e-6,
) -> None:
    ok = actual is not None and abs(float(actual) - expected) <= tol
    checks.append({
        "name": name,
        "expected": expected,
        "actual": actual,
        "pass": bool(ok),
    })


def run_factor_checks() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    inputs = {
        "ma": FactorInput(close=[10, 11, 12, 13, 14]),
        "vol": FactorInput(close=[10, 11, 12, 13, 14]),
        "rsi": FactorInput(close=[
            44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84,
            46.08, 45.89, 46.03, 45.61, 46.28, 46.28,
        ]),
        "macd": FactorInput(close=[1, 2, 3, 4, 5]),
        "vr": FactorInput(close=[10] * 5, volume=[100, 200, 300, 400, 500]),
        "rs": FactorInput(close=[10, 11, 12], benchmark=[100, 101, 102]),
    }

    # EMA(span=3, alpha=0.5):1 → 1.5 → 2.25 → 3.125 → 4.0625
    for i, expected in enumerate([1, 1.5, 2.25, 3.125, 4.0625]):
        _check(checks, f"EMA span=3 第{i + 1}点", expected, ema([1, 2, 3, 4, 5], 3)[i])

    _check(checks, "MA5 最近三根均值", 13.0, MAFactor(3)(inputs["ma"]))
    _check(checks, "RSI14 Wilder 参考序列", 70.46, RSIFactor(14)(inputs["rsi"]), tol=0.01)
    # DIF/DEA 由 alpha=0.5 / 0.4 的 EMA 递推,柱 = DIF - DEA(未放大口径)
    _check(checks, "MACD(2,4,2) 柱", 0.0714798354, MACDFactor(2, 4, 2)(inputs["macd"]), tol=1e-8)
    _check(checks, "波动率4 收益率总体标准差", 0.0086134301,
           VolatilityFactor(4)(inputs["vol"]), tol=1e-8)
    _check(checks, "量能比2 当日/两日均量", 500 / 450, VolumeRatioFactor(2)(inputs["vr"]), tol=1e-9)
    _check(checks, "相对强弱1 标的-基准收益", 12 / 11 - 102 / 101,
           RelativeStrengthFactor(1)(inputs["rs"]), tol=1e-9)

    # PIT 回归:完整序列含极端未来 bar,as_of 截断后必须与只用历史数据完全一致
    full = FactorInput(
        close=[10, 11, 12, 13, 14, 9999, 9999],
        volume=[100, 200, 300, 400, 500, 1, 1],
        dates=[
            "2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08",
            "2024-01-09", "2024-01-10",
        ],
        date="2024-01-08",
    )
    truncated = full.as_of("2024-01-08")
    before = MAFactor(3)(inputs["ma"])
    after = MAFactor(3)(truncated)
    _check(checks, "PIT:as_of 截断后 MA 与历史一致",
           float(before), float(after) if after is not None else None)
    _check(checks, "PIT:未截断会被未来 bar 污染(反向哨兵)",
           (14 + 9999 + 9999) / 3, MAFactor(3)(full))

    lines = ["## 因子口径闭式自检", "", "| 检查项 | 手算期望 | 实际 | 结果 |",
             "| --- | --- | --- | --- |"]
    for c in checks:
        lines.append(
            f"| {c['name']} | {c['expected']} | {c['actual']} | "
            f"{'PASS' if c['pass'] else 'FAIL'} |"
        )
    all_passed = all(c["pass"] for c in checks)
    lines += ["", f"**{sum(c['pass'] for c in checks)}/{len(checks)} 通过**", ""]
    return {
        "checks": checks,
        "all_passed": all_passed,
        "report_md": "\n".join(lines),
    }
