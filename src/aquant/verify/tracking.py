"""回测后的「下一步跟踪清单」(规则驱动,无 LLM)。

借鉴 Kairos 的 research_tracking:用显式规则表 + 阈值把诊断结果转成
``[{kind, key, label, value, note}]``,按类别排序,便于报告/MCP 直接展示。
所有规则都是纯函数,阈值写在表内可手算复核;没有触发项时给出兜底的防过拟合提示。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

__all__ = ["TrackingRule", "TRACKING_RULES", "build_tracking_checklist", "format_tracking_checklist"]

KIND_ORDER = ("信号", "风险", "成本", "口径", "验证")
DRAWDOWN_ALERT = 0.30
TURNOVER_ALERT = 0.20
LOW_WIN_RATE = 0.40
MIN_CLOSED_FOR_WIN_RATE = 5


@dataclass(frozen=True)
class TrackingRule:
    key: str
    kind: str
    label: str
    note: str
    # 返回 None 表示不触发;否则返回值展示在清单的 value 列
    measure: Callable[[Mapping[str, Any]], Any]


def _num(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _clue_containing(ctx: Mapping[str, Any], keyword: str) -> str | None:
    for text in (ctx.get("clues") or []):
        if keyword in str(text):
            return str(text)
    return None


def _trades(ctx: Mapping[str, Any]) -> list[Any]:
    value = ctx.get("trades") or []
    return list(value) if isinstance(value, (list, tuple)) else []


def _attr(ctx: Mapping[str, Any]) -> Mapping[str, Any]:
    value = ctx.get("attribution") or {}
    return value if isinstance(value, Mapping) else {}


def _low_win_rate(ctx: Mapping[str, Any]) -> str | None:
    tr = _attr(ctx).get("trades") or {}
    wr = _num(tr.get("win_rate"))
    if wr is None or (tr.get("closed_count") or 0) < MIN_CLOSED_FOR_WIN_RATE or wr >= LOW_WIN_RATE:
        return None
    return f"{wr:.0%}"


def _robustness_status(ctx: Mapping[str, Any]) -> str | None:
    rb = ctx.get("robustness")
    if isinstance(rb, Mapping) and rb.get("status") in ("fail", "warning"):
        return str(rb.get("status"))
    return None


TRACKING_RULES: tuple[TrackingRule, ...] = (
    TrackingRule(
        key="zero_trades", kind="信号", label="区间内零成交",
        note="信号未触发,先核对阈值与标的池;可放宽条件或换区间再试。",
        measure=lambda c: "0 笔" if not _trades(c) and (_num(c.get("total_returns")) in (None, 0.0)) else None,
    ),
    TrackingRule(
        key="low_win_rate", kind="信号", label="胜率偏低",
        note="低胜率靠少数大盈利维持时,注意连续亏损阶段的资金回撤,可加止损或信号过滤。",
        measure=_low_win_rate,
    ),
    TrackingRule(
        key="loss_concentration", kind="风险", label="亏损集中",
        note="复盘最差几笔的入场理由与出场纪律,优先于继续调参。",
        measure=lambda c: _clue_containing(c, "亏损高度集中"),
    ),
    TrackingRule(
        key="single_instrument", kind="风险", label="收益依赖单一标的",
        note="检验该标的的收益是否来自个别行情;分散标的或降低单票权重后再复测。",
        measure=lambda c: _clue_containing(c, "单一标的"),
    ),
    TrackingRule(
        key="deep_drawdown", kind="风险", label="最大回撤偏高",
        note="考虑加趋势过滤/分批止损,并用滚动窗口验证回撤是否稳定受控。",
        measure=lambda c: (
            f"{dd:.1%}" if (dd := _num(c.get("max_drawdown"))) is not None
            and dd > DRAWDOWN_ALERT else None
        ),
    ),
    TrackingRule(
        key="high_turnover", kind="成本", label="换手率偏高",
        note="成本侵蚀收益,可加信号过滤降低交易频率后对比净值。",
        measure=lambda c: (
            f"{to:.1%}" if (to := _num(c.get("turnover"))) is not None
            and to > TURNOVER_ALERT else None
        ),
    ),
    TrackingRule(
        key="no_benchmark", kind="口径", label="未设基准",
        note="传入 benchmark(如 000001.XSHG)对照大盘,否则无法区分 β 收益与真实超额。",
        measure=lambda c: "无基准" if c.get("benchmark_total_returns") is None else None,
    ),
    TrackingRule(
        key="open_auction_slippage", kind="口径", label="集合竞价少计滑点",
        note="开盘价成交口径不计滑点,收益偏乐观;横向比较时统一口径或按提示扣减。",
        measure=lambda c: (
            f"{n} 笔" if (n := (_attr(c).get("execution") or {}).get("open_auction_fills")) else None
        ),
    ),
    TrackingRule(
        key="robustness_fail", kind="验证", label="稳健性未通过",
        note="先用 platform_verify_walkforward / platform_verify_regimes 定位失效窗口,再改策略。",
        measure=_robustness_status,
    ),
    TrackingRule(
        key="forward_untracked", kind="验证", label="信号未做样本外跟踪",
        note="记录信号日后可用 platform_forward_returns 结算 D+1/D+5/D+10 的真实后市收益。",
        measure=lambda c: "未提供" if c.get("forward") is None else None,
    ),
)


def build_tracking_checklist(
    metrics: Mapping[str, Any] | None = None,
    *,
    trades: Sequence[Any] | None = None,
    attribution: Mapping[str, Any] | None = None,
    robustness: Mapping[str, Any] | None = None,
    forward: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """按规则表生成跟踪清单;任何输入缺失都按「未触发/未知」处理,不抛异常。"""
    metrics = metrics or {}
    attr = attribution or {}
    ctx: dict[str, Any] = {
        **metrics,
        "trades": trades or [],
        "attribution": attr,
        "clues": attr.get("clues") or [],
        "robustness": robustness,
        "forward": forward,
    }
    items: list[dict[str, Any]] = []
    for rule in TRACKING_RULES:
        try:
            value = rule.measure(ctx)
        except Exception:  # noqa: BLE001 - 清单是旁路增强,规则异常不能影响主流程
            continue
        if value is None:
            continue
        items.append({
            "kind": rule.kind, "key": rule.key, "label": rule.label,
            "value": value, "note": rule.note,
        })
    items.sort(key=lambda item: (KIND_ORDER.index(item["kind"]), item["key"]))
    return items


def format_tracking_checklist(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """渲染为 Markdown 行(报告直接复用)。"""
    if not items:
        return [
            "本次未触发重点跟踪规则。防过拟合:用 platform_verify_walkforward 做"
            "滚动窗口稳定性检查后再下结论。",
        ]
    lines: list[str] = []
    last_kind: str | None = None
    for item in items:
        kind = str(item.get("kind", ""))
        if kind != last_kind:
            lines.append(f"- **{kind}**")
            last_kind = kind
        lines.append(
            f"  - {item.get('label')}({item.get('value')}):{item.get('note')}"
        )
    return lines
