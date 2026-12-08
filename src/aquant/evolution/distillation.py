"""高手经验蒸馏:交割单反推 → 文字规则提取 → 言行交叉验证 → 量化转化。

产出物(规则、因子参数、策略配置)全部纳入经验库与因子库复用,并可交给
竞技场/回测验证。本模块只读用户提供的样本数据,不联网、不获取隐私数据。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "Trade", "ExpertProfile", "parse_trades", "infer_profile",
    "cross_validate", "profile_to_selection_config", "distill_expert",
]


_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "date": ("date", "日期", "交易日", "time"),
    "oid": ("oid", "code", "代码", "证券代码", "标的", "order_book_id"),
    "side": ("side", "方向", "买卖", "交易方向"),
    "quantity": ("quantity", "数量", "成交量", "股数", "shares"),
    "price": ("price", "价格", "成交价", "成交价格"),
    "industry": ("industry", "行业", "申万行业"),
    "market_cap": ("market_cap", "市值", "总市值"),
    "pe": ("pe", "pe_ttm", "市盈率"),
}


@dataclass(frozen=True)
class Trade:
    date: str
    oid: str
    side: str
    quantity: float
    price: float
    industry: str = ""
    market_cap: float | None = None
    pe: float | None = None

    @property
    def is_buy(self) -> bool:
        return self.side.strip().lower() in ("buy", "b", "买", "买入")


@dataclass
class ExpertProfile:
    buy_count: int = 0
    sell_count: int = 0
    industries: dict[str, float] = field(default_factory=dict)
    avg_holding_days: float | None = None
    avg_market_cap: float | None = None
    avg_pe: float | None = None
    text_rules: dict[str, Any] = field(default_factory=dict)
    text_industries: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "buy_count": self.buy_count,
            "sell_count": self.sell_count,
            "industries": dict(self.industries),
            "avg_holding_days": self.avg_holding_days,
            "avg_market_cap": self.avg_market_cap,
            "avg_pe": self.avg_pe,
            "text_rules": dict(self.text_rules),
            "text_industries": list(self.text_industries),
        }


def _get(row: Mapping[str, Any], key: str) -> Any:
    for alias in _COLUMN_ALIASES[key]:
        if alias in row:
            return row[alias]
    # 大小写不敏感回退:券商导出的表头常见 "PE" / "Code" 等写法
    lowered = {str(k).lower(): v for k, v in row.items()}
    for alias in _COLUMN_ALIASES[key]:
        if alias.lower() in lowered:
            return lowered[alias.lower()]
    return None


def _float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _iso_date(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    text = str(value or "").strip().replace("/", "-")
    if len(text) >= 10:
        return text[:10]
    return text


def parse_trades(rows: Iterable[Mapping[str, Any]]) -> list[Trade]:
    """兼容中英文列名;跳过关键字段缺失的行,不抛异常中断整份交割单。"""
    trades: list[Trade] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        oid = str(_get(row, "oid") or "").strip()
        side = str(_get(row, "side") or "").strip()
        quantity = _float(_get(row, "quantity"))
        price = _float(_get(row, "price"))
        day = _iso_date(_get(row, "date"))
        if not oid or not side or quantity is None or price is None or not day:
            continue
        trades.append(Trade(
            date=day, oid=oid, side=side, quantity=quantity, price=price,
            industry=str(_get(row, "industry") or "").strip(),
            market_cap=_float(_get(row, "market_cap")),
            pe=_float(_get(row, "pe")),
        ))
    return sorted(trades, key=lambda t: (t.date, t.oid))


def _number_after(text: str, pattern: str) -> float | None:
    match = re.search(pattern, text)
    if not match:
        return None
    return _float(match.group(1))


def _extract_text_rules(notes: str) -> dict[str, Any]:
    rules: dict[str, Any] = {}
    if not notes:
        return rules
    stop = _number_after(notes, r"(?:止损|最大回撤)[^\d]{0,8}(\d+(?:\.\d+)?)\s*%")
    if stop is not None:
        rules["stop_loss"] = stop / 100.0
    position = _number_after(notes, r"(?:单票|单只|仓位上限)[^\d]{0,8}(\d+(?:\.\d+)?)\s*%")
    if position is not None:
        rules["max_single_weight"] = position / 100.0
    pe = _number_after(notes, r"(?:PE|市盈率)[^\d]{0,8}(?:低于|不超过|≤|<)?\s*(\d+(?:\.\d+)?)")
    if pe is not None:
        rules["pe_max"] = pe
    turnover = _number_after(notes, r"(?:持有|持仓)[^\d]{0,8}(\d+(?:\.\d+)?)\s*天")
    if turnover is not None:
        rules["holding_days"] = turnover
    for keyword, style in (("龙头", "龙头"), ("打板", "打板"), ("趋势", "趋势"),
                           ("价值", "价值"), ("成长", "成长")):
        if keyword in notes:
            rules.setdefault("styles", []).append(style)
    return rules


_KNOWN_INDUSTRIES = (
    "银行", "医药", "生物医药", "食品饮料", "白酒", "新能源", "半导体", "电子",
    "计算机", "消费", "地产", "军工", "券商", "保险", "汽车", "光伏", "储能",
)


def infer_profile(trades: Sequence[Trade], notes: str = "") -> ExpertProfile:
    """从买入记录反推行业偏好、持仓周期、市值与估值偏好,并解析文字规则。"""
    buys = [t for t in trades if t.is_buy]
    sells = [t for t in trades if not t.is_buy]
    industry_counts: dict[str, int] = {}
    for trade in buys:
        if trade.industry:
            industry_counts[trade.industry] = industry_counts.get(trade.industry, 0) + 1
    total = sum(industry_counts.values())
    industries = {k: round(v / total, 10) for k, v in sorted(industry_counts.items())} if total else {}

    buy_dates: dict[str, list[str]] = {}
    for trade in buys:
        buy_dates.setdefault(trade.oid, []).append(trade.date)
    holding: list[float] = []
    for trade in sells:
        opens = buy_dates.get(trade.oid) or []
        if not opens:
            continue
        first = min(opens)
        try:
            days = (date.fromisoformat(trade.date) - date.fromisoformat(first)).days
        except ValueError:
            continue
        if days >= 0:
            holding.append(float(days))

    caps = [t.market_cap for t in buys if t.market_cap is not None]
    pes = [t.pe for t in buys if t.pe is not None]
    rules = _extract_text_rules(notes)
    text_industries = tuple(i for i in _KNOWN_INDUSTRIES if i in notes)
    return ExpertProfile(
        buy_count=len(buys),
        sell_count=len(sells),
        industries=industries,
        avg_holding_days=sum(holding) / len(holding) if holding else None,
        avg_market_cap=sum(caps) / len(caps) if caps else None,
        avg_pe=sum(pes) / len(pes) if pes else None,
        text_rules=rules,
        text_industries=text_industries,
    )


def cross_validate(profile: ExpertProfile, trades: Sequence[Trade]) -> dict[str, Any]:
    """用交割单核对文字自述,输出言行一致度与冲突项(只做可手算的规则比对)。"""
    checks: list[dict[str, Any]] = []
    inconsistencies: list[str] = []
    rules = profile.text_rules
    max_weight = rules.get("max_single_weight")
    if max_weight is not None and trades:
        by_oid: dict[str, float] = {}
        for trade in trades:
            if trade.is_buy:
                by_oid[trade.oid] = by_oid.get(trade.oid, 0.0) + abs(trade.quantity * trade.price)
        total = sum(by_oid.values())
        if total > 0:
            largest = max(by_oid.values()) / total
            passed = largest <= float(max_weight) + 1e-9
            checks.append({"rule": "单票上限", "claimed": max_weight, "observed": largest,
                           "passed": passed})
            if not passed:
                inconsistencies.append(f"自述单票上限 {max_weight:.1%},交割单最大 {largest:.1%}")
    holding_days = rules.get("holding_days")
    if holding_days is not None and profile.avg_holding_days is not None:
        passed = abs(profile.avg_holding_days - float(holding_days)) <= max(3.0, float(holding_days) * 0.5)
        checks.append({"rule": "持有天数", "claimed": holding_days,
                       "observed": profile.avg_holding_days, "passed": passed})
        if not passed:
            inconsistencies.append(
                f"自述持有 {holding_days} 天,实际 {profile.avg_holding_days:.1f} 天"
            )
    if profile.text_industries:
        observed = set(profile.industries)
        overlap = len(observed & set(profile.text_industries)) / len(profile.text_industries)
        checks.append({"rule": "行业偏好", "claimed": list(profile.text_industries),
                       "observed": sorted(observed), "passed": overlap > 0})
        if overlap == 0:
            inconsistencies.append("文字自述行业与交割单行业无交集")
    passed_count = sum(1 for c in checks if c["passed"])
    return {
        "checks": checks,
        "inconsistencies": inconsistencies,
        "consistency": round(passed_count / len(checks), 10) if checks else 0.5,
    }


def profile_to_selection_config(profile: ExpertProfile) -> dict[str, Any]:
    """把蒸馏结果转成四步选股配置的覆盖片段,直接喂给模板生成器。"""
    config: dict[str, Any] = {}
    if profile.industries:
        top = sorted(profile.industries.items(), key=lambda item: item[1], reverse=True)[:3]
        config["industry"] = {"focus": [name for name, _ in top]}
    if "max_single_weight" in profile.text_rules:
        weight = float(profile.text_rules["max_single_weight"])
        tiers = {
            "stable": min(0.08, max(0.03, weight)),
            "growth": min(0.06, max(0.02, weight * 0.75)),
            "potential": min(0.03, max(0.01, weight * 0.4)),
        }
        config["allocation"] = {"tier_per_name_max": tiers}
    if profile.avg_pe is not None:
        config["valuation"] = {"peer_pe_max": profile.avg_pe * 1.2}
    if "stop_loss" in profile.text_rules:
        config["risk"] = {"stop_loss": profile.text_rules["stop_loss"]}
    return config


def distill_expert(
    trades: Iterable[Mapping[str, Any]],
    notes: str = "",
    *,
    name: str = "",
    backtest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """完整蒸馏流程:解析 → 反推 → 交叉验证 → 规则转化 → 验证结论。"""
    parsed = parse_trades(trades)
    profile = infer_profile(parsed, notes)
    validation = cross_validate(profile, parsed)
    config = profile_to_selection_config(profile)
    result: dict[str, Any] = {
        "name": name,
        "trade_count": len(parsed),
        "profile": profile.to_dict(),
        "validation": validation,
        "config": config,
        "rules": {
            "selection": config.get("industry") or {},
            "position": config.get("allocation") or {},
            "risk": config.get("risk") or {},
        },
        "verification": "pending",
    }
    if backtest:
        metrics = backtest.get("metrics") or backtest
        sharpe = _float(metrics.get("sharpe"))
        result["verification"] = {
            "sharpe": sharpe,
            "total_returns": _float(metrics.get("total_returns")),
            "passed": bool(sharpe is not None and sharpe > 0),
        }
    elif parsed:
        result["verification"] = "pending_backtest"
    return result
