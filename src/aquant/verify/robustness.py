"""Layer 4 扩展:滚动窗口稳定性(walk-forward)与市场状态分段压力测试。

两者都对"同一段连续回测"的策略净值与基准净值做切片统计:一次回测、零 LLM、纯函数,
数字可手算复核(与 attribution.py 同一口径)。

滚动窗口(walk-forward)
- 按交易日把区间切成连续的测试窗(每窗 test_days 天),每窗之前留 train_days 天作为
  观察期 —— 对应"用一段历史研究、紧接的下一段检验"的 walk-forward 时间结构;
- 策略是固定规则的代码而不是参数集,本平台不在窗内重新拟合参数:这里回答的是
  "同一套规则在不同时间段的表现是否稳定",而不是"参数寻优后的样本外表现";
- 窗口指标:策略 / 基准收益与超额、窗内最大回撤、年化波动、已平仓交易与胜率;
- 判定(阈值全部展示):窗数 ≥ 3、跑赢基准的窗口占比、连续跑输的窗数、最差窗超额。

市场状态分段(regime)
- 用基准相对其 ma_days 日均线的位置给每个交易日贴标签:偏离 > band 为上行(up),
  < -band 为下行(down),其间为震荡(side);开头 ma_days-1 天为预热期,不参与统计;
- 分段统计策略与基准(按日复利)的收益、超额、日胜率、波动、回撤,直接回答
  "策略在上行 / 下行 / 震荡里各自表现如何";
- 判定(阈值全部展示):下行市回撤、下行市是否比基准抗跌、是否有任一状态跑赢基准、
  区间是否覆盖足够多的市场状态。

年化口径与 RQAlpha 一致:一年按 252 个交易日计。
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from typing import Any

from aquant.verify.attribution import _series, closed_trades, drawdown_episodes

TRADING_DAYS_PER_YEAR = 252

# 判定阈值(全部展示在报告里,用户可自行复核)
MIN_WINDOWS = 3                      # 滚动稳定性至少需要 3 个测试窗
MIN_WIN_RATE = 0.5                   # 至少一半的窗口跑赢基准
MAX_LOSING_STREAK = 3                # 连续跑输基准的窗口数上限
WORST_WINDOW_EXCESS_FLOOR = -0.10    # 最差窗口超额收益下限
SEVERE_WIN_RATE = 0.35               # 跑赢占比低于此值直接 fail
SEVERE_WORST_EXCESS = -0.20          # 最差窗口超额低于此值直接 fail
DOWN_DRAWDOWN_LIMIT = 0.25           # 下行市中策略回撤上限(绝对值)
DOWN_DEFENSIVE_TOLERANCE = 0.05      # 下行市中策略收益不得比基准低超过 5 个百分点
MIN_REGIMES = 2                      # 压力测试至少覆盖 2 种市场状态

REGIME_ORDER = ("up", "side", "down")
REGIME_LABELS = {"up": "上行", "side": "震荡", "down": "下行"}

_EMPTY_METRICS: dict[str, Any] = {
    "strategy_return": None, "benchmark_return": None, "excess": None, "daily_win_rate": None,
    "avg_daily_excess": None, "volatility": None, "max_drawdown": None, "benchmark_max_drawdown": None,
    "closed_trades": 0, "trade_win_rate": None,
}


# ---------------------------------------------------------------------------
# 公共小工具
# ---------------------------------------------------------------------------
def _round(value: float | None, digits: int = 6) -> float | None:
    return round(value, digits) if value is not None else None


def _pct(value: Any) -> str:
    return f"{value:.1%}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "—"


def _fmt_value(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def _pstdev(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def _annualized_vol(daily: list[float]) -> float | None:
    std = _pstdev(daily)
    return std * math.sqrt(TRADING_DAYS_PER_YEAR) if std is not None else None


def _compound(returns: list[float]) -> float | None:
    """按日复利;空列表返回 None。"""
    if not returns:
        return None
    growth = 1.0
    for r in returns:
        growth *= 1.0 + r
    return growth - 1.0


def _value_at_or_before(dates: list[str], values: list[float], day: str) -> float | None:
    """dates 为升序 'YYYY-MM-DD';取 day 当日或之前最近一个交易日的值。"""
    idx = bisect_right(dates, day) - 1
    return values[idx] if idx >= 0 else None


def _check(rule: str, passed: bool, value: Any, threshold: Any, note: str) -> dict[str, Any]:
    return {"rule": rule, "value": value, "threshold": threshold, "passed": bool(passed), "note": note}


def _drawdown_of(dates: list[str], values: list[float]) -> float:
    """一段子序列的最大回撤(以子序列首值为起点)。"""
    episodes = drawdown_episodes(dates, values)
    return episodes[0]["depth"] if episodes else 0.0


def _trade_stats(closed: list[dict[str, Any]], days: set[str]) -> dict[str, Any]:
    """出场日落在给定交易日集合内的已平仓交易:笔数与胜率。"""
    picks = [t for t in closed if str(t.get("exit_date")) in days]
    wins = sum(1 for t in picks if (t.get("pnl") or 0) > 0)
    return {"closed_trades": len(picks), "trade_win_rate": (wins / len(picks)) if picks else None}


def _closed_or_empty(trades: Any) -> list[dict[str, Any]]:
    """成交明细 → 已平仓交易;明细缺失或损坏时按无成交处理(旁路统计不阻塞主结果)。"""
    try:
        return closed_trades(trades)[0]
    except Exception:  # noqa: BLE001
        return []


# ---------------------------------------------------------------------------
# 滚动窗口稳定性(walk-forward)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Window:
    """一个测试窗及其之前的观察期(日期均为交易日,'YYYY-MM-DD')。"""

    index: int
    train_start: str
    train_end: str
    test_start: str
    test_end: str


def rolling_windows(dates: list[str], *, train_days: int = 126, test_days: int = 21) -> tuple[list[Window], int]:
    """按交易日切出连续的测试窗,返回 (窗口列表, 末尾不足一个窗口的剩余交易日数)。

    第 i 个测试窗 = dates[train_days + i·test_days : train_days + (i+1)·test_days],
    其观察期 = 紧挨着窗口之前的 train_days 个交易日。窗口始终满长,不产生残窗。
    """
    if train_days < 1 or test_days < 1:
        raise ValueError("train_days 与 test_days 必须 ≥ 1")
    n = len(dates)
    windows: list[Window] = []
    start_idx = train_days
    while start_idx + test_days <= n:
        test = dates[start_idx:start_idx + test_days]
        train = dates[start_idx - train_days:start_idx]
        windows.append(Window(
            index=len(windows) + 1,
            train_start=train[0], train_end=train[-1],
            test_start=test[0], test_end=test[-1],
        ))
        start_idx += test_days
    return windows, max(0, n - start_idx)


def window_stats(
    dates: list[str],
    values: list[float],
    bench_dates: list[str],
    bench_values: list[float],
    window: Window,
    closed: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """单个测试窗的指标;基准点(窗口开始前的最后一个交易日)不存在时返回 None。

    窗收益 = 窗末净值 / 基准点净值 - 1;窗内回撤与波动按 [基准点, 窗口各日] 这段计算。
    """
    i0 = bisect_left(dates, window.test_start)
    i1 = bisect_right(dates, window.test_end) - 1
    if i0 == 0 or i1 < i0 or not values[base_idx := i0 - 1]:
        return None
    seg_dates = [dates[base_idx], *dates[i0:i1 + 1]]
    seg_values = [values[base_idx], *values[i0:i1 + 1]]
    daily = [seg_values[k] / seg_values[k - 1] - 1 for k in range(1, len(seg_values))]
    strategy_return = values[i1] / values[base_idx] - 1

    b_base = _value_at_or_before(bench_dates, bench_values, dates[base_idx])
    b_end = _value_at_or_before(bench_dates, bench_values, dates[i1])
    bench_return = (b_end / b_base - 1) if (b_base and b_end is not None) else None

    out: dict[str, Any] = {
        **window.__dict__,
        "strategy_return": _round(strategy_return),
        "benchmark_return": _round(bench_return),
        "excess": _round(strategy_return - bench_return) if bench_return is not None else None,
        "max_drawdown": _round(_drawdown_of(seg_dates, seg_values)),
        "volatility": _round(_annualized_vol(daily)),
    }
    if closed is not None:
        out.update(_trade_stats(closed, set(dates[i0:i1 + 1])))
    return out


def summarize_windows(windows: list[dict[str, Any]]) -> dict[str, Any]:
    """窗口汇总:胜率、稳定性、最差 / 最好窗口、连续跑输、收益集中度。"""
    if not windows:
        return {
            "win_rate": None, "positive_rate": None, "mean_excess": None, "std_excess": None,
            "stability_ratio": None, "max_losing_streak": 0, "profit_concentration": None,
            "worst": None, "best": None,
        }
    with_bench = [w for w in windows if w.get("excess") is not None]
    excess = [w["excess"] for w in with_bench]
    returns = [w["strategy_return"] for w in windows if w.get("strategy_return") is not None]
    positives = [r for r in returns if r > 0]
    mean_excess = sum(excess) / len(excess) if excess else None
    std_excess = _pstdev(excess) if excess else None
    streak = best_streak = 0
    for w in windows:
        if w.get("excess") is not None and w["excess"] > 0:
            streak = 0
        else:
            streak += 1
            best_streak = max(best_streak, streak)
    worst = min(with_bench, key=lambda w: w["excess"]) if with_bench else None
    best_window = max((w for w in windows if w.get("strategy_return") is not None),
                      key=lambda w: w["strategy_return"], default=None)
    return {
        "win_rate": _round(sum(1 for e in excess if e > 0) / len(excess)) if excess else None,
        "positive_rate": _round(len(positives) / len(returns)) if returns else None,
        "mean_excess": _round(mean_excess),
        "std_excess": _round(std_excess),
        "stability_ratio": _round(mean_excess / std_excess) if (mean_excess is not None and std_excess) else None,
        "max_losing_streak": best_streak,
        # 收益集中度:最大单窗收益占全部盈利窗口收益之和的比例(1.0 = 盈利全部来自一个窗口)
        "profit_concentration": _round(max(positives) / sum(positives)) if positives else None,
        "worst": {k: worst.get(k) for k in ("index", "test_start", "test_end", "strategy_return",
                                            "benchmark_return", "excess")} if worst else None,
        "best": {k: best_window.get(k) for k in ("index", "test_start", "test_end", "strategy_return")}
        if best_window else None,
    }


def walk_forward_checks(windows: list[dict[str, Any]], summary: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """滚动稳定性判定;返回 (checks, status),status ∈ pass / warning / fail / insufficient。"""
    ok_count = len(windows) >= MIN_WINDOWS
    count_check = _check(
        "window_count", ok_count, len(windows), f">= {MIN_WINDOWS}",
        "测试窗太少(区间不够长)时,稳定性结论没有统计意义",
    )
    if not ok_count:
        return [count_check], "insufficient"
    checks = [count_check]

    win_rate = summary.get("win_rate")
    ok_wr = win_rate is not None and win_rate >= MIN_WIN_RATE
    checks.append(_check(
        "window_win_rate", ok_wr, win_rate, f">= {MIN_WIN_RATE}",
        "至少一半的测试窗跑赢基准,否则策略的超额收益不稳定",
    ))
    streak = summary.get("max_losing_streak") or 0
    ok_st = streak <= MAX_LOSING_STREAK
    checks.append(_check(
        "losing_streak", ok_st, streak, f"<= {MAX_LOSING_STREAK}",
        "连续多个窗口跑输基准,说明策略在整段时间内失效",
    ))
    worst_excess = (summary.get("worst") or {}).get("excess")
    ok_wst = worst_excess is None or worst_excess >= WORST_WINDOW_EXCESS_FLOOR
    checks.append(_check(
        "worst_window_excess", ok_wst, worst_excess, f">= {WORST_WINDOW_EXCESS_FLOOR}",
        "最差窗口的超额收益过低,说明存在策略完全不适用的行情",
    ))
    if (win_rate is not None and win_rate < SEVERE_WIN_RATE) or (
        worst_excess is not None and worst_excess < SEVERE_WORST_EXCESS
    ):
        return checks, "fail"
    return checks, ("pass" if all(c["passed"] for c in checks) else "warning")


def walk_forward(
    portfolio: Any,
    benchmark: Any = None,
    trades: Any = None,
    *,
    train_days: int = 126,
    test_days: int = 21,
) -> dict[str, Any]:
    """滚动窗口稳定性:对一段连续回测的净值序列做 walk-forward 切片统计。"""
    dates, values = _series(portfolio)
    bench_dates, bench_values = _series(benchmark) if benchmark is not None else ([], [])
    windows, tail_days = rolling_windows(dates, train_days=train_days, test_days=test_days)
    closed = _closed_or_empty(trades)  # 无成交明细时按 0 笔处理,保证各窗字段齐全
    stats = [
        s for s in (
            window_stats(dates, values, bench_dates, bench_values, w, closed) for w in windows
        ) if s is not None
    ]
    summary = summarize_windows(stats)
    checks, status = walk_forward_checks(stats, summary)
    return {
        "kind": "walk_forward",
        "start": dates[0] if dates else None,
        "end": dates[-1] if dates else None,
        "trading_days": len(values),
        "train_days": train_days,
        "test_days": test_days,
        "window_count": len(stats),
        "tail_days": tail_days,
        "windows": stats,
        "summary": summary,
        "checks": checks,
        "status": status,
    }


def format_walk_forward(result: dict[str, Any]) -> str:
    """滚动稳定性报告(Markdown,供 MCP 工具与人读)。"""
    s = result.get("summary") or {}
    ratio = "%.2f" % s["stability_ratio"] if s.get("stability_ratio") is not None else "—"
    lines = [
        "## 滚动窗口稳定性(walk-forward,确定性计算)",
        "",
        f"- 区间 {result.get('start')} ~ {result.get('end')}({result.get('trading_days')} 个交易日);"
        f"观察期 {result.get('train_days')} 天 / 测试窗 {result.get('test_days')} 天,"
        f"共 {result.get('window_count')} 个测试窗(末尾剩余 {result.get('tail_days')} 天)",
        f"- 判定:{str(result.get('status')).upper()}",
        "",
    ]
    if result.get("windows"):
        lines.append("| # | 测试窗 | 策略收益 | 基准收益 | 超额 | 窗内回撤 | 年化波动 | 平仓笔数 | 交易胜率 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for w in result["windows"]:
            lines.append(
                f"| {w['index']} | {w['test_start']} ~ {w['test_end']} | {_pct(w['strategy_return'])} | "
                f"{_pct(w.get('benchmark_return'))} | {_pct(w.get('excess'))} | {_pct(w['max_drawdown'])} | "
                f"{_pct(w.get('volatility'))} | {w.get('closed_trades', '—')} | {_pct(w.get('trade_win_rate'))} |"
            )
        lines.append("")
    if result.get("window_count"):
        lines += [
            f"- 跑赢基准的窗口占比 {_pct(s.get('win_rate'))};绝对收益为正的窗口占比 {_pct(s.get('positive_rate'))}",
            f"- 窗口超额均值 {_pct(s.get('mean_excess'))} / 标准差 {_pct(s.get('std_excess'))}"
            f"(稳定性比值 {ratio});连续跑输基准的最长窗数 {s.get('max_losing_streak')}",
            f"- 收益集中度(最大单窗占全部盈利窗口之和){_pct(s.get('profit_concentration'))}",
        ]
    lines += ["", "### 判定规则"]
    for c in result.get("checks") or []:
        lines.append(
            f"- [{'✓' if c['passed'] else '✗'}] {c['rule']}:{_fmt_value(c['value'])}(要求 {c['threshold']})—— {c['note']}"
        )
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 市场状态分段(regime)
# ---------------------------------------------------------------------------
def classify_regimes(
    bench_dates: list[str], bench_values: list[float], *, ma_days: int = 60, band: float = 0.02,
) -> dict[str, str | None]:
    """按"基准相对 ma_days 日均线的偏离"给基准的每个交易日贴市场状态标签。

    偏离 > band → 'up'(上行);< -band → 'down'(下行);其间 → 'side'(震荡)。
    开头 ma_days-1 天均线不足,记 None(预热期)。返回 {日期: 标签}。
    """
    if ma_days < 2:
        raise ValueError("ma_days 必须 ≥ 2")
    labels: dict[str, str | None] = {}
    for i, (day, value) in enumerate(zip(bench_dates, bench_values)):
        if i < ma_days - 1:
            labels[day] = None
            continue
        ma = sum(bench_values[i - ma_days + 1:i + 1]) / ma_days
        deviation = value / ma - 1 if ma else 0.0
        labels[day] = "up" if deviation > band else ("down" if deviation < -band else "side")
    return labels


def regime_checks(segments: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """市场状态分段判定;返回 (checks, status),status ∈ pass / warning / fail / insufficient。"""
    present = [k for k in REGIME_ORDER if segments[k]["days"] > 0]
    coverage = _check(
        "regime_coverage", len(present) >= MIN_REGIMES, len(present), f">= {MIN_REGIMES}",
        "区间需要覆盖至少两种市场状态,否则压力测试没有意义",
    )
    if not coverage["passed"]:
        return [coverage], "insufficient"
    checks = [coverage]

    down = segments["down"]
    if down["days"]:
        dd = down["max_drawdown"]
        checks.append(_check(
            "down_drawdown", dd is not None and dd >= -DOWN_DRAWDOWN_LIMIT, dd, f">= {-DOWN_DRAWDOWN_LIMIT}",
            "下行市中的策略回撤必须有上限",
        ))
        excess = down["excess"]
        checks.append(_check(
            "down_defensive", excess is None or excess >= -DOWN_DEFENSIVE_TOLERANCE, excess,
            f">= {-DOWN_DEFENSIVE_TOLERANCE}",
            "下行市中策略收益不得比基准低超过 5 个百分点(不抗跌)",
        ))
    alpha_regimes = [k for k in REGIME_ORDER if (segments[k]["excess"] or 0) > 0]
    checks.append(_check(
        "regime_alpha", bool(alpha_regimes), alpha_regimes, "非空",
        "在所有市场状态下都跑不赢基准,说明策略没有超额收益来源",
    ))
    failed = {c["rule"] for c in checks if not c["passed"]}
    if "down_drawdown" in failed or {"down_defensive", "regime_alpha"} <= failed:
        return checks, "fail"
    return checks, ("pass" if not failed else "warning")


def regime_segments(
    portfolio: Any,
    benchmark: Any,
    trades: Any = None,
    *,
    ma_days: int = 60,
    band: float = 0.02,
) -> dict[str, Any]:
    """市场状态分段压力测试:对一段连续回测的策略与基准净值做分段统计。

    :raises ValueError: 净值序列不足,或缺少基准净值(benchmark='none' 时无法划分市场状态)。
    """
    dates, values = _series(portfolio)
    bench_dates, bench_values = _series(benchmark)
    if len(values) < 2:
        raise ValueError("策略净值序列不足两个交易日,无法做市场状态分段")
    if len(bench_values) < ma_days:
        raise ValueError(f"基准净值不足 {ma_days} 个交易日,无法计算 {ma_days} 日均线来划分市场状态")
    closed = _closed_or_empty(trades)

    labels = classify_regimes(bench_dates, bench_values, ma_days=ma_days, band=band)
    bench_at = [_value_at_or_before(bench_dates, bench_values, d) for d in dates]
    idx_by_regime: dict[str, list[int]] = {key: [] for key in REGIME_ORDER}
    warmup = 0
    for i in range(1, len(dates)):
        label = labels.get(dates[i])
        if label in idx_by_regime and values[i - 1]:
            idx_by_regime[label].append(i)
        else:
            warmup += 1  # 预热期(均线不足)或当日没有基准标签
    total = sum(len(v) for v in idx_by_regime.values())

    segments: dict[str, dict[str, Any]] = {}
    for key in REGIME_ORDER:
        idx = idx_by_regime[key]
        if not idx:
            segments[key] = {"regime": key, "label": REGIME_LABELS[key], "days": 0, "share": None, **_EMPTY_METRICS}
            continue
        strat_daily = [values[i] / values[i - 1] - 1 for i in idx]
        bench_daily = [
            (bench_at[i] / bench_at[i - 1] - 1) if (bench_at[i] is not None and bench_at[i - 1]) else None
            for i in idx
        ]
        pairs = [(a, b) for a, b in zip(strat_daily, bench_daily) if b is not None]
        strategy_return = _compound(strat_daily)
        benchmark_return = _compound([b for b in bench_daily if b is not None]) if pairs else None
        sub_dates = [dates[i] for i in idx]
        sub_bench = [bench_at[i] for i in idx]
        trade_stats = _trade_stats(closed, set(sub_dates))
        segments[key] = {
            "regime": key,
            "label": REGIME_LABELS[key],
            "days": len(idx),
            "share": _round(len(idx) / total) if total else None,
            "strategy_return": _round(strategy_return),
            "benchmark_return": _round(benchmark_return),
            "excess": _round(strategy_return - benchmark_return)
            if (strategy_return is not None and benchmark_return is not None) else None,
            "daily_win_rate": _round(sum(1 for a, b in pairs if a > b) / len(pairs)) if pairs else None,
            "avg_daily_excess": _round(sum(a - b for a, b in pairs) / len(pairs)) if pairs else None,
            "volatility": _round(_annualized_vol(strat_daily)),
            "max_drawdown": _round(_drawdown_of(sub_dates, [values[i] for i in idx])),
            "benchmark_max_drawdown": (
                _round(_drawdown_of(sub_dates, sub_bench)) if all(v is not None for v in sub_bench) else None
            ),
            **trade_stats,
        }

    checks, status = regime_checks(segments)
    return {
        "kind": "regime",
        "start": dates[0],
        "end": dates[-1],
        "trading_days": len(values),
        "ma_days": ma_days,
        "band": band,
        "warmup_days": warmup,
        "classified_days": total,
        "regimes": segments,
        "checks": checks,
        "status": status,
    }


def format_regimes(result: dict[str, Any]) -> str:
    """市场状态分段报告(Markdown,供 MCP 工具与人读)。"""
    lines = [
        "## 市场状态分段压力测试(确定性计算)",
        "",
        f"- 区间 {result.get('start')} ~ {result.get('end')}({result.get('trading_days')} 个交易日);"
        f"按基准相对 {result.get('ma_days')} 日均线的偏离划分(阈值 ±{result.get('band', 0):.0%}),"
        f"预热期 {result.get('warmup_days')} 天不参与统计",
        f"- 判定:{str(result.get('status')).upper()}",
        "",
        "| 市场状态 | 交易日 | 占比 | 策略收益 | 基准收益 | 超额 | 日胜率 | 年化波动 | 策略回撤 | 基准回撤 | 平仓笔数 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for key in REGIME_ORDER:
        seg = (result.get("regimes") or {}).get(key) or {}
        lines.append(
            f"| {REGIME_LABELS[key]} | {seg.get('days', 0)} | {_pct(seg.get('share'))} | "
            f"{_pct(seg.get('strategy_return'))} | {_pct(seg.get('benchmark_return'))} | {_pct(seg.get('excess'))} | "
            f"{_pct(seg.get('daily_win_rate'))} | {_pct(seg.get('volatility'))} | {_pct(seg.get('max_drawdown'))} | "
            f"{_pct(seg.get('benchmark_max_drawdown'))} | {seg.get('closed_trades', 0)} |"
        )
    lines += ["", "### 判定规则"]
    for c in result.get("checks") or []:
        lines.append(
            f"- [{'✓' if c['passed'] else '✗'}] {c['rule']}:{_fmt_value(c['value'])}(要求 {c['threshold']})—— {c['note']}"
        )
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 真实回测入口(一次回测;校验与执行异常类型与 run_backtest 一致)
# ---------------------------------------------------------------------------
# 超额收益对照 / 划分市场状态所用的默认基准(上证指数);调用方未指定基准时使用
DEFAULT_REGIME_BENCHMARK = "000001.XSHG"


def _run_and_report(code, start, end, bundle_path, analyze, *, cash, benchmark, mod_overrides):
    """执行一次回测并交给 analyze(净值, 基准净值, 成交明细)做切片统计。"""
    from aquant.runner.backtest import key_metrics, run_backtest

    result = run_backtest(
        code, start, end, bundle_path=bundle_path,
        cash=cash, benchmark=benchmark, mod_overrides=mod_overrides,
    )
    report = analyze(result.portfolio, result.benchmark_portfolio, result.trades)
    report["metrics"] = key_metrics(result)
    report["benchmark"] = benchmark
    return report


def run_walk_forward(
    code: str,
    start: str,
    end: str,
    bundle_path: str,
    *,
    train_days: int = 126,
    test_days: int = 21,
    cash: float | None = None,
    benchmark: str | None = None,
    mod_overrides: dict | None = None,
) -> dict[str, Any]:
    """一次回测 + 滚动窗口稳定性(REST /api/verify/walkforward 与 MCP 共用)。

    超额收益必须有对照:未指定基准时按上证指数计算。
    """
    return _run_and_report(
        code, start, end, bundle_path,
        lambda portfolio, bench, trades: walk_forward(
            portfolio, bench, trades, train_days=train_days, test_days=test_days,
        ),
        cash=cash, benchmark=benchmark or DEFAULT_REGIME_BENCHMARK, mod_overrides=mod_overrides,
    )


def run_regime_segments(
    code: str,
    start: str,
    end: str,
    bundle_path: str,
    *,
    ma_days: int = 60,
    band: float = 0.02,
    cash: float | None = None,
    benchmark: str | None = None,
    mod_overrides: dict | None = None,
) -> dict[str, Any]:
    """一次回测 + 市场状态分段压力测试;未指定基准时按上证指数划分市场状态。"""
    return _run_and_report(
        code, start, end, bundle_path,
        lambda portfolio, bench, trades: regime_segments(
            portfolio, bench, trades, ma_days=ma_days, band=band,
        ),
        cash=cash, benchmark=benchmark or DEFAULT_REGIME_BENCHMARK, mod_overrides=mod_overrides,
    )
