"""每日复盘归因:把回测指标、归因诊断、因子检验汇总为可回溯的结构化产物。

规则驱动、阈值可手算复核;不调用 LLM 也能产出完整清单,接入 LLM 时只做措辞润色,
不改变判定结果。产物落盘 ~/.aquant/reviews/,供经验库与复盘 Agent 检索。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

__all__ = ["ReviewReport", "build_review", "ReviewStore", "DEFAULT_REVIEW_THRESHOLDS"]


DEFAULT_REVIEW_THRESHOLDS: dict[str, float] = {
    "min_sharpe": 0.0,
    "max_drawdown": 0.20,
    "max_turnover": 10.0,
    "min_trades": 1,
}


@dataclass
class ReviewReport:
    id: str
    date: str
    metrics: dict[str, Any] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    score: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "date": self.date,
            "metrics": dict(self.metrics),
            "findings": [dict(f) for f in self.findings],
            "actions": [dict(a) for a in self.actions],
            "score": round(self.score, 10),
        }


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def build_review(
    date: str,
    *,
    metrics: Mapping[str, Any] | None = None,
    attribution: Mapping[str, Any] | None = None,
    factor_reports: Mapping[str, Any] | None = None,
    checklist: Sequence[Any] | None = None,
    thresholds: Mapping[str, float] | None = None,
) -> ReviewReport:
    """规则化复盘:收益拆解线索 + 因子状态 + 跟踪清单 → findings/actions。"""
    th = {**DEFAULT_REVIEW_THRESHOLDS, **dict(thresholds or {})}
    metrics = dict(metrics or {})
    findings: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []

    def add(text: str, severity: str, action: str) -> None:
        findings.append({"text": text, "severity": severity})
        actions.append({"text": action, "severity": severity})

    trades = _num(metrics.get("trade_count"))
    if trades is None:
        trades = _num(metrics.get("total_trades"))
    if trades is not None and trades < float(th["min_trades"]):
        add("回测期间零成交", "high", "放宽信号阈值或检查标的池是否为空")
    sharpe = _num(metrics.get("sharpe"))
    if sharpe is not None and sharpe < float(th["min_sharpe"]):
        add(f"夏普 {sharpe:.2f} 低于 {float(th['min_sharpe']):.2f}", "high",
            "复核择时过滤条件与成本假设")
    drawdown = _num(metrics.get("max_drawdown"))
    if drawdown is not None and drawdown > float(th["max_drawdown"]):
        add(f"最大回撤 {drawdown:.1%} 超过 {float(th['max_drawdown']):.0%}", "high",
            "收紧单票上限或加入趋势总开关")
    turnover = _num(metrics.get("turnover"))
    if turnover is not None and turnover > float(th["max_turnover"]):
        add(f"换手率 {turnover:.1f} 高于 {float(th['max_turnover']):.1f}", "medium",
            "降低调仓频率或扩大信号滞回区间")

    for key, report in (factor_reports or {}).items():
        status = str((report or {}).get("status") or "")
        if status == "失效":
            add(f"因子 {key} 检验失效", "high", f"暂停 {key} 并提出替代假设")
        elif status == "观察" and (report or {}).get("notes"):
            add(f"因子 {key} 待观察:{(report or {}).get('notes')[0]}", "low",
                f"延长 {key} 的观察窗口")

    if attribution:
        worst = attribution.get("worst_drawdown") or attribution.get("worst_period")
        if worst:
            add(f"归因显示最差区间:{worst}", "medium", "检查该区间政策/行业事件冲击")

    for item in checklist or []:
        text = str(item.get("text") if isinstance(item, Mapping) else item)
        if text:
            severity = str(item.get("severity") or "medium") if isinstance(item, Mapping) else "medium"
            add(text, severity, f"复核跟踪清单:{text}")

    penalty = sum(0.15 if f["severity"] == "high" else
                  0.08 if f["severity"] == "medium" else 0.02 for f in findings)
    score = max(0.0, 1.0 - penalty)
    payload = {
        "date": date, "metrics": metrics,
        "findings": findings, "actions": actions, "score": score,
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]
    return ReviewReport(
        id=f"rv_{date.replace('-', '')}_{digest}",
        date=date,
        metrics=metrics,
        findings=findings,
        actions=actions,
        score=score,
    )


class ReviewStore:
    """复盘产物文件存储(每份一个 JSON,按日期前缀便于回溯)。"""

    def __init__(self, dir: str | Path | None = None) -> None:
        self.dir = Path(dir) if dir is not None else Path.home() / ".aquant" / "reviews"

    def save(self, report: ReviewReport) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{report.id}.json"
        payload = report.to_dict()
        payload.setdefault("saved_at", datetime.now().isoformat(timespec="seconds"))
        path.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
        return path

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.dir.exists():
            return []
        items = []
        for path in sorted(self.dir.glob("rv_*.json"), reverse=True)[:limit]:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                items.append(data)
        return items

    def get(self, review_id: str) -> dict[str, Any] | None:
        path = self.dir / f"{review_id}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None
