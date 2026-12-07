"""回测归因(Layer 4 的补充):对一次回测的净值曲线与成交明细做确定性归因。

设计原则(与平台口径一致):全部是纯函数,不调 LLM、不访问网络 —— 算出来的数字
可以手算复核,同一个回测结果永远得到同一份归因。产出三件事:
1. 分期:最差 N 段回撤(峰值日 / 谷底日 / 深度 / 是否修复)、月度与年度收益(可带基准对照);
2. 分笔:按标的 FIFO 配对买卖成交,得到每笔已平仓交易的盈亏、收益率、持有天数;
3. 线索:由上面两项按规则生成"亏在哪"的诊断线索,供 AI 自动优化、多轮改码与
   MCP 诊断工具使用 —— 此前优化 prompt 只有换手 / 成本 / 回撤 / 胜率等汇总数字,
   LLM 无从得知亏损集中在哪里。

输入口径与 Runner 返回一致(``compute_from_result``):portfolio 为 sys_analyser 的
净值 DataFrame(index=交易日, 列 total_value),trades 为 rqalpha 成交明细 DataFrame
或同构的 dict 列表,benchmark 为基准净值序列(可选)。
"""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import date, datetime
from typing import Any

from aquant.config.schema import load_defaults

# 线索阈值(经验值;写进 prompt 的判定都以此为准,可手算复核)
WORST_TRADES_CONCENTRATION = 0.6   # 最差 5 笔占已实现亏损的比例 ≥ 60% → 亏损集中
SINGLE_INSTRUMENT_SHARE = 0.8      # 单一标的贡献 ≥ 80% 已实现净盈亏 → 收益依赖单一标的
SYSTEMIC_DRAWDOWN_RATIO = 0.5      # 回撤窗口内基准跌幅 ≥ 策略回撤的一半 → 系统性回撤
# rqalpha 日线:集合竞价成交的 trading_datetime 为当日 00:00,handle_bar 下单成交为 15:00
OPEN_AUCTION_CUTOFF = "09:30:00"
EPS = 1e-9


# ---------------------------------------------------------------------------
# 归一化:数值 / 日期 / 序列
# ---------------------------------------------------------------------------
def _f(x: Any) -> float | None:
    """宽松取数:None / 非数值 / NaN → None。"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _ymd(value: Any) -> str | None:
    """日期统一成 'YYYY-MM-DD':支持 datetime、'YYYY-MM-DD HH:MM'、int YYYYMMDD。"""
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and float(value).is_integer():
        s = f"{int(value):08d}"
        return f"{s[:4]}-{s[4:6]}-{s[6:]}" if len(s) == 8 else None
    text = str(value).strip()
    if len(text) >= 10 and text[4] == "-":
        return text[:10]
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return None


def _series(source: Any) -> tuple[list[str], list[float]]:
    """净值序列归一化为 (日期列表, 数值列表),按原顺序、只保留能解析的点。

    接受 DataFrame(优先 total_value / unit_net_value 列)、[(date, value)]、
    [{"date", "net_value"|"value"|"total_value"}];无法识别返回空。
    """
    dates: list[str] = []
    values: list[float] = []
    if source is None:
        return dates, values
    if hasattr(source, "columns") and hasattr(source, "index"):
        if len(source) == 0:
            return dates, values
        col = next(
            (c for c in ("total_value", "unit_net_value", "net_value", "value") if c in source.columns),
            source.columns[0] if len(source.columns) else None,
        )
        if col is None:
            return dates, values
        for idx, val in zip(source.index, source[col]):
            d, v = _ymd(idx), _f(val)
            if d is not None and v is not None:
                dates.append(d)
                values.append(v)
        return dates, values
    for item in source:
        if isinstance(item, dict):
            d = _ymd(item.get("date"))
            v = _f(item.get("net_value", item.get("value", item.get("total_value"))))
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            d, v = _ymd(item[0]), _f(item[1])
        else:
            d, v = None, None
        if d is not None and v is not None:
            dates.append(d)
            values.append(v)
    return dates, values


def _rows(trades: Any) -> list[dict[str, Any]]:
    """成交明细归一化为 dict 列表(DataFrame / dict 列表 / Trade 对象列表)。"""
    if trades is None:
        return []
    if hasattr(trades, "to_dict"):
        return list(trades.to_dict("records"))
    out: list[dict[str, Any]] = []
    for t in trades:
        if isinstance(t, dict):
            out.append(t)
            continue
        out.append({
            "datetime": getattr(t, "datetime", None) or getattr(t, "trading_datetime", None),
            "order_book_id": getattr(t, "order_book_id", None),
            "side": getattr(t, "side", None),
            "last_price": getattr(t, "last_price", None),
            "last_quantity": getattr(t, "last_quantity", None),
            "commission": getattr(t, "commission", 0),
            "tax": getattr(t, "tax", 0),
        })
    return out


def _pick(row: dict[str, Any], *keys: str) -> Any:
    """按顺序取第一个存在且非空的键(兼容 rqalpha 不同版本的列名)。"""
    for k in keys:
        v = row.get(k)
        if v is not None:
            return v
    return None


# ---------------------------------------------------------------------------
# 分期:回撤区间 / 月度与年度收益
# ---------------------------------------------------------------------------
def drawdown_episodes(dates: list[str], values: list[float], top: int = 3) -> list[dict[str, Any]]:
    """最深的 top 段回撤(按深度升序,最深在前)。

    一段回撤从前高(峰值)开始,到净值重新回到峰值(修复)或序列结束(未修复)为止;
    嵌套在其中的小回撤不单独计数。depth 为负数(如 -0.25 表示回撤 25%),
    days_to_trough / days_to_recover 按序列内的点数(回测日频下即交易日数)。
    """
    episodes: list[dict[str, Any]] = []
    if len(values) < 2:
        return episodes

    def close(peak_i: int, peak_v: float, trough_i: int, trough_v: float, recovery_i: int | None) -> None:
        episodes.append({
            "peak_date": dates[peak_i],
            "trough_date": dates[trough_i],
            "recovery_date": dates[recovery_i] if recovery_i is not None else None,
            "depth": trough_v / peak_v - 1 if peak_v else 0.0,
            "peak_value": round(peak_v, 4),
            "trough_value": round(trough_v, 4),
            "days_to_trough": trough_i - peak_i,
            "days_to_recover": (recovery_i - trough_i) if recovery_i is not None else None,
            "ongoing": recovery_i is None,
        })

    peak_i, peak_v, trough_i, trough_v = 0, values[0], 0, values[0]
    for i in range(1, len(values)):
        v = values[i]
        if v >= peak_v:
            if trough_v < peak_v:
                close(peak_i, peak_v, trough_i, trough_v, i)
            peak_i, peak_v, trough_i, trough_v = i, v, i, v
        elif v < trough_v:
            trough_i, trough_v = i, v
    if trough_v < peak_v:
        close(peak_i, peak_v, trough_i, trough_v, None)
    episodes.sort(key=lambda e: e["depth"])
    return episodes[: max(0, top)]


def window_return(dates: list[str], values: list[float], start: str, end: str) -> float | None:
    """序列在 [start, end] 窗口的收益。

    起点取 start 当日或之前最近的值(窗口起点早于序列首日时以序列首值为基),
    终点取 end 当日或之前最近的值;窗口与序列完全没有重叠返回 None。
    """
    if not dates or start > dates[-1] or end < dates[0]:
        return None
    v0 = v1 = None
    for d, v in zip(dates, values):
        if d <= start:
            v0 = v
        if d <= end:
            if v0 is None:
                v0 = v
            v1 = v
        else:
            break
    if v0 is None or v1 is None or abs(v0) < EPS:
        return None
    return v1 / v0 - 1


def _period_returns(dates: list[str], values: list[float], yearly: bool) -> list[dict[str, Any]]:
    """按自然月(yearly=False)或自然年聚合:本期末净值 / 上期末净值 - 1;首期以序列首个净值为基。"""
    out: list[dict[str, Any]] = []
    key = None
    base = last = None
    for d, v in zip(dates, values):
        k = d[:4] if yearly else d[:7]
        if k != key:
            if key is not None and base is not None and abs(base) > EPS:
                out.append({"period": key, "return": last / base - 1})
            key, base, last = k, (last if last is not None else v), v
        else:
            last = v
    if key is not None and base is not None and abs(base) > EPS:
        out.append({"period": key, "return": last / base - 1})
    return out


def period_returns(
    dates: list[str], values: list[float], bench: tuple[list[str], list[float]] | None = None, *, yearly: bool = False,
) -> list[dict[str, Any]]:
    """分期收益(月度或年度),可带基准同期收益与超额。"""
    bench_map = {p["period"]: p["return"] for p in _period_returns(*bench, yearly)} if bench else {}
    out = []
    for p in _period_returns(dates, values, yearly):
        b = bench_map.get(p["period"])
        out.append({
            "period": p["period"],
            "return": p["return"],
            "benchmark_return": b,
            "excess": (p["return"] - b) if b is not None else None,
        })
    return out


def _extreme(periods: list[dict[str, Any]], worst: bool, n: int = 3) -> list[dict[str, Any]]:
    ranked = sorted(periods, key=lambda p: p["return"], reverse=not worst)
    return [dict(p) for p in ranked[:n] if (p["return"] < 0 if worst else p["return"] > 0)]


# ---------------------------------------------------------------------------
# 执行口径:集合竞价成交 vs bar 内成交
# ---------------------------------------------------------------------------
def _is_open_auction(row: dict[str, Any]) -> bool:
    """成交是否发生在集合竞价。rqalpha 6.5.0 日线下,open_auction 订单以当日 00:00 的时间戳
    记成交、按开盘价成交且不计滑点;handle_bar 下单以 15:00 记成交、按收盘价计滑点。
    没有时间信息的明细(手工构造的测试数据等)按 bar 内成交处理。
    """
    raw = _pick(row, "trading_datetime", "datetime")
    if isinstance(raw, datetime):
        return raw.hour < 9
    text = str(raw).strip() if raw is not None else ""
    if len(text) >= 19 and text[4] == "-" and text[10] in " T":
        return text[11:19] < OPEN_AUCTION_CUTOFF
    if len(text) == 14 and text.isdigit():
        return text[8:] < "093000"
    return False


def execution_profile(trades: Any) -> dict[str, Any]:
    """成交执行画像:集合竞价与 bar 内成交的笔数 / 金额,以及集合竞价少计的滑点估算。

    集合竞价订单不经过滑点模型(rqalpha matcher/base.py::_get_execution_price),
    ``missing_slippage`` = 集合竞价成交金额 × 平台默认滑点,即换回保守口径应扣掉的金额。
    """
    rate = float(load_defaults()["slippage"]["value"])
    out: dict[str, Any] = {
        "open_auction_fills": 0, "bar_fills": 0,
        "open_auction_turnover": 0.0, "bar_turnover": 0.0,
        "slippage_rate": rate, "missing_slippage": 0.0,
    }
    for row in _rows(trades):
        price = _f(_pick(row, "last_price", "price"))
        qty = _f(_pick(row, "last_quantity", "quantity"))
        amount = price * qty if price and qty and qty > 0 else 0.0
        if _is_open_auction(row):
            out["open_auction_fills"] += 1
            out["open_auction_turnover"] += amount
        else:
            out["bar_fills"] += 1
            out["bar_turnover"] += amount
    out["missing_slippage"] = round(out["open_auction_turnover"] * rate, 2)
    out["open_auction_turnover"] = round(out["open_auction_turnover"], 2)
    out["bar_turnover"] = round(out["bar_turnover"], 2)
    return out


# ---------------------------------------------------------------------------
# 分笔:FIFO 配对的已平仓交易
# ---------------------------------------------------------------------------
def closed_trades(trades: Any) -> tuple[list[dict[str, Any]], int]:
    """按标的 FIFO 配对买卖成交,返回 (已平仓交易列表, 期末未平仓批次数)。

    每笔已平仓交易的盈亏 =(卖出价 - 买入价)× 数量 - 按数量分摊的买卖两端费用
    (佣金 + 印花税);return_pct = 盈亏 / 买入金额(不含费用)。只做多头配对
    (平台仅支持股票现货账户),卖出数量超过已持仓的部分忽略。
    """
    lots: dict[str, deque] = defaultdict(deque)
    closed: list[dict[str, Any]] = []
    for t in _rows(trades):
        oid = str(_pick(t, "order_book_id") or "")
        side = str(_pick(t, "side") or "").upper()
        price = _f(_pick(t, "last_price", "price"))
        qty = _f(_pick(t, "last_quantity", "quantity"))
        d = _ymd(_pick(t, "datetime", "trading_datetime", "trading_date", "date"))
        if not oid or price is None or qty is None or qty <= 0 or d is None:
            continue
        cost = (_f(_pick(t, "commission")) or 0.0) + (_f(_pick(t, "tax")) or 0.0)
        if side.endswith("BUY"):
            lots[oid].append({"date": d, "qty": qty, "price": price, "cost": cost})
        elif side.endswith("SELL"):
            remaining = qty
            while remaining > EPS and lots[oid]:
                lot = lots[oid][0]
                take = min(remaining, lot["qty"])
                entry_cost = lot["cost"] * take / lot["qty"]
                exit_cost = cost * take / qty
                pnl = (price - lot["price"]) * take - entry_cost - exit_cost
                closed.append({
                    "order_book_id": oid,
                    "entry_date": lot["date"],
                    "exit_date": d,
                    "quantity": take,
                    "entry_price": lot["price"],
                    "exit_price": price,
                    "pnl": pnl,
                    "return_pct": pnl / (lot["price"] * take) if lot["price"] else 0.0,
                    "holding_days": _calendar_days(lot["date"], d),
                })
                lot["qty"] -= take
                lot["cost"] -= entry_cost
                remaining -= take
                if lot["qty"] <= EPS:
                    lots[oid].popleft()
    open_lots = sum(len(q) for q in lots.values())
    closed.sort(key=lambda c: (c["exit_date"], c["order_book_id"]))
    return closed, open_lots


def _calendar_days(start: str, end: str) -> int | None:
    try:
        return (date.fromisoformat(end) - date.fromisoformat(start)).days
    except ValueError:
        return None


def _by_instrument(closed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    agg: dict[str, dict[str, Any]] = {}
    for t in closed:
        a = agg.setdefault(t["order_book_id"], {"order_book_id": t["order_book_id"], "count": 0, "pnl": 0.0, "wins": 0})
        a["count"] += 1
        a["pnl"] += t["pnl"]
        a["wins"] += 1 if t["pnl"] > 0 else 0
    out = []
    for a in agg.values():
        out.append({
            "order_book_id": a["order_book_id"], "count": a["count"], "pnl": round(a["pnl"], 2),
            "win_rate": a["wins"] / a["count"] if a["count"] else None,
        })
    out.sort(key=lambda a: a["pnl"], reverse=True)
    return out


def _round_trade(t: dict[str, Any]) -> dict[str, Any]:
    return {
        "order_book_id": t["order_book_id"],
        "entry_date": t["entry_date"],
        "exit_date": t["exit_date"],
        "quantity": t["quantity"],
        "entry_price": round(t["entry_price"], 4),
        "exit_price": round(t["exit_price"], 4),
        "pnl": round(t["pnl"], 2),
        "return_pct": round(t["return_pct"], 6),
        "holding_days": t["holding_days"],
    }


# ---------------------------------------------------------------------------
# 汇总入口
# ---------------------------------------------------------------------------
def compute_attribution(
    portfolio: Any = None,
    trades: Any = None,
    benchmark: Any = None,
    *,
    top: int = 3,
    trades_top: int = 5,
) -> dict[str, Any] | None:
    """汇总归因结果(JSON 友好);净值序列不足两点时返回 None。

    返回结构:
    - start / end / trading_days / total_return / max_drawdown;
    - drawdowns:最差 top 段回撤(含基准同期收益 benchmark_return,无基准为 None);
    - monthly / yearly:逐期收益(return / benchmark_return / excess);
    - worst_months / best_months:最差 / 最好 3 个月;
    - trades:已平仓笔数、胜率、盈亏比、期末未平仓批次、最差 / 最好 trades_top 笔、分标的汇总;
    - execution:集合竞价 / bar 内成交的笔数与金额、集合竞价少计的滑点(见 execution_profile);
    - missing_slippage_return:少计滑点占初始资金的比例;
    - benchmark_total_return:基准全区间收益(无基准为 None)。
    """
    dates, values = _series(portfolio)
    if len(values) < 2:
        return None
    b_dates, b_values = _series(benchmark)
    bench = (b_dates, b_values) if len(b_values) >= 2 else None

    drawdowns = drawdown_episodes(dates, values, top=top)
    for ep in drawdowns:
        ep["depth"] = round(ep["depth"], 6)
        ep["benchmark_return"] = (
            round(window_return(b_dates, b_values, ep["peak_date"], ep["trough_date"]), 6) if bench else None
        )
    monthly = [
        {**p, "return": round(p["return"], 6),
         "benchmark_return": round(p["benchmark_return"], 6) if p["benchmark_return"] is not None else None,
         "excess": round(p["excess"], 6) if p["excess"] is not None else None}
        for p in period_returns(dates, values, bench)
    ]
    yearly = [
        {**p, "return": round(p["return"], 6),
         "benchmark_return": round(p["benchmark_return"], 6) if p["benchmark_return"] is not None else None,
         "excess": round(p["excess"], 6) if p["excess"] is not None else None}
        for p in period_returns(dates, values, bench, yearly=True)
    ]
    execution = execution_profile(trades)
    closed, open_lots = closed_trades(trades)
    wins = [t for t in closed if t["pnl"] > 0]
    losses = [t for t in closed if t["pnl"] < 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in losses)
    by_rank = sorted(closed, key=lambda t: t["pnl"])
    return {
        "start": dates[0],
        "end": dates[-1],
        "trading_days": len(values),
        "total_return": round(values[-1] / values[0] - 1, 6) if values[0] else None,
        "max_drawdown": drawdowns[0]["depth"] if drawdowns else 0.0,
        "benchmark_total_return": (
            round(b_values[-1] / b_values[0] - 1, 6) if bench and b_values[0] else None
        ),
        "drawdowns": drawdowns,
        "execution": execution,
        # 集合竞价成交少计的滑点,折算成占初始资金的比例(收益率口径的乐观偏差上界)
        "missing_slippage_return": execution["missing_slippage"] / values[0] if values[0] else None,
        "monthly": monthly,
        "yearly": yearly,
        "worst_months": _extreme(monthly, worst=True),
        "best_months": _extreme(monthly, worst=False),
        "trades": {
            "closed_count": len(closed),
            "open_lots": open_lots,
            "win_rate": len(wins) / len(closed) if closed else None,
            "gross_profit": round(gross_win, 2),
            "gross_loss": round(gross_loss, 2),
            "profit_loss_ratio": (gross_win / len(wins)) / (gross_loss / len(losses))
            if wins and losses and gross_loss else None,
            "worst": [_round_trade(t) for t in by_rank[:trades_top]],
            "best": [_round_trade(t) for t in sorted(closed, key=lambda t: t["pnl"], reverse=True)[:trades_top]],
            "by_instrument": _by_instrument(closed),
        },
    }


def compute_from_result(result: Any) -> dict[str, Any] | None:
    """从 Runner 返回(dict 或 BacktestResult 对象)计算归因,并附上规则线索 ``clues``。

    任何异常返回 None(非关键路径):归因是旁路增强,绝不影响回测主链路。
    """
    def get(key: str) -> Any:
        return result.get(key) if isinstance(result, dict) else getattr(result, key, None)

    try:
        attr = compute_attribution(
            portfolio=get("portfolio"), trades=get("trades"), benchmark=get("benchmark_portfolio"),
        )
        if attr is not None:
            attr["clues"] = attribution_clues(attr)
        return attr
    except Exception:  # noqa: BLE001 - 归因是旁路增强,绝不影响回测主链路
        return None


def compact_attribution(attr: dict[str, Any] | None) -> dict[str, Any] | None:
    """归因结果的精简版(供会话版本快照与优化轮次历史落盘,控制体积)。"""
    if not attr:
        return None
    return {
        "total_return": attr.get("total_return"),
        "max_drawdown": attr.get("max_drawdown"),
        "benchmark_total_return": attr.get("benchmark_total_return"),
        "drawdowns": attr.get("drawdowns", []),
        "worst_months": attr.get("worst_months", []),
        "best_months": attr.get("best_months", []),
        "clues": attr.get("clues") if attr.get("clues") is not None else attribution_clues(attr),
        "execution": attr.get("execution"),
        "missing_slippage_return": attr.get("missing_slippage_return"),
        "trades": {
            k: (attr.get("trades") or {}).get(k)
            for k in ("closed_count", "open_lots", "win_rate", "profit_loss_ratio", "worst", "best", "by_instrument")
        },
    }


# ---------------------------------------------------------------------------
# 线索与渲染
# ---------------------------------------------------------------------------
def attribution_clues(attr: dict[str, Any] | None) -> list[str]:
    """由归因结果按规则生成诊断线索(确定性;用于优化 prompt 与诊断工具)。"""
    if not attr:
        return []
    clues: list[str] = []
    tr = attr.get("trades") or {}

    # 1. 亏损是否集中在少数交易(只数亏损单:最差 N 笔里可能混有盈利单)
    worst = tr.get("worst") or []
    gross_loss = float(tr.get("gross_loss") or 0.0)
    losers = [t for t in worst if t["pnl"] < 0]
    worst_loss = -sum(t["pnl"] for t in losers)
    if len(losers) >= 3 and gross_loss > 0 and worst_loss / gross_loss >= WORST_TRADES_CONCENTRATION:
        names = "、".join(dict.fromkeys(t["order_book_id"] for t in losers)) or "—"
        clues.append(
            f"亏损高度集中:最差 {len(losers)} 笔亏损交易贡献了 {worst_loss / gross_loss:.0%} 的已实现亏损"
            f"(合计 {worst_loss:.0f} 元,涉及 {names}),优先复盘这些交易的入场理由与出场纪律"
        )

    # 2. 收益是否依赖单一标的
    by_inst = tr.get("by_instrument") or []
    net = sum(a["pnl"] for a in by_inst)
    if len(by_inst) >= 2 and net > 0 and by_inst[0]["pnl"] >= SINGLE_INSTRUMENT_SHARE * net:
        a = by_inst[0]
        share = a["pnl"] / net
        if share >= 1:
            # 单一标的盈利超过全部净盈亏(占比 >100% 直接写成百分比会难以理解)
            detail = f"盈利 {a['pnl']:.0f} 元,超过策略全部已实现净盈亏 {net:.0f} 元,其余标的合计亏损"
        else:
            detail = f"贡献已实现盈亏的 {share:.0%}"
        clues.append(
            f"收益高度依赖单一标的 {a['order_book_id']}({detail}),"
            "注意集中度风险:可考虑分散持仓或加单一标的仓位上限"
        )

    # 3. 最差标的("持续"仅用于 ≥ 2 笔,单笔亏损不下"持续"的结论)
    if len(by_inst) >= 2 and by_inst[-1]["pnl"] < 0:
        a = by_inst[-1]
        verb = "持续拖累" if a["count"] >= 2 else "拖累"
        clues.append(
            f"{a['order_book_id']} {verb}(已平仓 {a['count']} 笔,合计 {a['pnl']:.0f} 元,"
            f"胜率 {(a.get('win_rate') or 0):.0%}):检查该标的是否适合当前策略逻辑"
        )

    # 4. 最大回撤:与基准同期对照,区分系统性回撤与策略自身问题
    dd = (attr.get("drawdowns") or [None])[0]
    if dd and dd["depth"] < 0:
        span = f"{dd['peak_date']} → {dd['trough_date']}(历时 {dd['days_to_trough']} 个交易日"
        span += ",仍未修复)" if dd["ongoing"] else f",{dd['days_to_recover']} 个交易日后修复)"
        b = dd.get("benchmark_return")
        if b is None:
            clues.append(f"最大回撤 {dd['depth']:.1%} 发生在 {span}:复盘该区间的持仓与出场逻辑")
        elif b <= SYSTEMIC_DRAWDOWN_RATIO * dd["depth"]:
            clues.append(
                f"最大回撤 {dd['depth']:.1%} 发生在 {span},同期基准 {b:.1%}:属系统性回撤,"
                "可考虑加入大盘趋势择时或仓位管理,而非改动选股逻辑"
            )
        else:
            clues.append(
                f"最大回撤 {dd['depth']:.1%} 发生在 {span},同期基准 {b:.1%}:回撤主要来自策略自身,"
                "重点检查该区间的信号与持仓"
            )

    # 5. 最差月份
    worst_months = [m for m in (attr.get("worst_months") or []) if m["return"] < 0]
    if worst_months:
        detail = "、".join(f"{m['period']} {m['return']:.1%}" for m in worst_months)
        total = sum(m["return"] for m in worst_months)
        clue = f"最差 {len(worst_months)} 个月:{detail}(简单合计 {total:.1%})"
        bench_same = [m.get("benchmark_return") for m in worst_months if m.get("benchmark_return") is not None]
        if len(bench_same) == len(worst_months) and all(b < 0 for b in bench_same):
            clue += ";这些月份基准同步下跌,属市场系统性走弱"
        clues.append(clue)

    # 6. 胜率与盈亏比
    wr, plr = tr.get("win_rate"), tr.get("profit_loss_ratio")
    closed_count = int(tr.get("closed_count") or 0)
    if closed_count >= 5 and wr is not None and plr is not None:
        if wr < 0.4 and plr < 1.2:
            clues.append(
                f"胜率 {wr:.0%} 与盈亏比 {plr:.2f} 双低(已平仓 {closed_count} 笔):"
                "信号质量不足,考虑提高入场过滤强度或让盈利单跑得更久"
            )
        elif wr < 0.4:
            clues.append(
                f"胜率仅 {wr:.0%}(盈亏比 {plr:.2f},已平仓 {closed_count} 笔):"
                "低胜率靠大盈利维持,注意连续亏损时的资金回撤,可加入止损或信号过滤"
            )

    # 7. 成交口径:集合竞价成交不计滑点(成本偏乐观,属口径说明而非策略缺陷)
    ex = attr.get("execution") or {}
    if ex.get("open_auction_fills"):
        rate = float(ex.get("slippage_rate") or 0.0)
        text = (
            f"{ex['open_auction_fills']} 笔成交发生在集合竞价(次日开盘价成交,引擎未计滑点):"
            f"按平台 {rate:.1%} 滑点口径应再扣减约 {float(ex.get('missing_slippage') or 0.0):.0f} 元"
        )
        share = attr.get("missing_slippage_return")
        if share:
            text += f",约合初始资金的 {_share_text(share)}"
        clues.append(text + ";这是成本口径提示而非策略缺陷,横向比较收益时注意口径偏乐观")
    return clues


def attribution_brief(attr: dict[str, Any] | None) -> list[str]:
    """归因要点(逐条短句,供 prompt 使用,控制 token;与 clues 的区别是只陈述事实)。"""
    if not attr:
        return []
    lines: list[str] = []
    dd = (attr.get("drawdowns") or [None])[0]
    if dd and dd["depth"] < 0:
        b = dd.get("benchmark_return")
        text = f"最大回撤 {dd['depth']:.1%}:{dd['peak_date']} → {dd['trough_date']}"
        text += f"(基准同期 {b:.1%})" if b is not None else ""
        text += ",仍未修复" if dd["ongoing"] else f",{dd['recovery_date']} 修复"
        lines.append(text)
    tr = attr.get("trades") or {}
    worst = tr.get("worst") or []
    if worst:
        lines.append("最差交易:" + ";".join(
            f"{t['order_book_id']} {t['entry_date']}→{t['exit_date']} {t['pnl']:.0f} 元({t['return_pct']:.1%})"
            for t in worst if t["pnl"] < 0
        ))
    worst_months = [m for m in (attr.get("worst_months") or []) if m["return"] < 0]
    best_months = attr.get("best_months") or []
    if worst_months:
        lines.append("最差月份:" + "、".join(f"{m['period']} {m['return']:.1%}" for m in worst_months))
    if best_months:
        lines.append("最好月份:" + "、".join(f"{m['period']} {m['return']:.1%}" for m in best_months))
    if tr.get("closed_count"):
        text = f"已平仓 {tr['closed_count']} 笔,胜率 {_pct(tr.get('win_rate'))}"
        if tr.get("profit_loss_ratio") is not None:
            text += f",盈亏比 {tr['profit_loss_ratio']:.2f}"
        lines.append(text)
    return lines


def _pct(v: Any) -> str:
    return f"{v:.1%}" if isinstance(v, (int, float)) else "—"


def _share_text(v: Any) -> str:
    """占初始资金的比例:≥ 0.01% 写百分比,更小写 bp(避免四舍五入成 0.00%)。"""
    v = float(v)
    return f"{v:.2%}" if v >= 1e-4 else f"{v * 1e4:.1f} bp"


def format_attribution(attr: dict[str, Any] | None) -> str:
    """把归因结果渲染成 Markdown(供 MCP 诊断工具与人读报告;与 prompt 用的线索分开)。"""
    if not attr:
        return "(无归因数据:净值序列不足或回测未产生结果)"
    tr = attr.get("trades") or {}
    lines = [
        "## 归因诊断(确定性计算,无 LLM)",
        "",
        f"- 区间 {attr.get('start')} ~ {attr.get('end')}({attr.get('trading_days')} 个交易日),"
        f"总收益 {_pct(attr.get('total_return'))},最大回撤 {_pct(attr.get('max_drawdown'))}"
        + (f",同期基准 {_pct(attr.get('benchmark_total_return'))}" if attr.get("benchmark_total_return") is not None else ""),
        "",
        "### 最差回撤区间",
        "",
        "| 峰值日 | 谷底日 | 深度 | 基准同期 | 修复 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for d in attr.get("drawdowns") or []:
        lines.append(
            f"| {d['peak_date']} | {d['trough_date']} | {_pct(d['depth'])} | {_pct(d.get('benchmark_return'))} | "
            + ("仍未修复" if d["ongoing"] else f"{d['recovery_date']}({d['days_to_recover']} 个交易日)") + " |"
        )
    if not attr.get("drawdowns"):
        lines.append("| — | — | 无回撤 | — | — |")
    lines += ["", f"### 最差 {len(tr.get('worst') or [])} 笔交易(已平仓,FIFO 配对,含费用)", "",
              "| 标的 | 入场 | 出场 | 盈亏(元) | 收益率 | 持有天数 |", "| --- | --- | --- | --- | --- | --- |"]
    for t in tr.get("worst") or []:
        lines.append(
            f"| {t['order_book_id']} | {t['entry_date']} | {t['exit_date']} | {t['pnl']:.0f} | "
            f"{_pct(t['return_pct'])} | {t['holding_days'] if t['holding_days'] is not None else '—'} |"
        )
    if not tr.get("worst"):
        lines.append("| — | — | — | 无已平仓交易 | — | — |")
    lines += ["", "### 月度收益(最差 / 最好 3 个月)", ""]
    wm = "、".join(f"{m['period']} {_pct(m['return'])}" for m in attr.get("worst_months") or []) or "无下跌月份"
    bm = "、".join(f"{m['period']} {_pct(m['return'])}" for m in attr.get("best_months") or []) or "无上涨月份"
    lines += [f"- 最差:{wm}", f"- 最好:{bm}"]
    if tr.get("closed_count"):
        lines.append(
            f"- 已平仓 {tr['closed_count']} 笔,胜率 {_pct(tr.get('win_rate'))},"
            f"盈亏比 {tr['profit_loss_ratio']:.2f}" if tr.get("profit_loss_ratio") is not None else
            f"- 已平仓 {tr['closed_count']} 笔,胜率 {_pct(tr.get('win_rate'))}"
        )
    if tr.get("open_lots"):
        lines.append(f"- 期末未平仓 {tr['open_lots']} 批(未计入已实现盈亏)")
    ex = attr.get("execution") or {}
    if ex.get("open_auction_fills"):
        tail = ""
        if attr.get("missing_slippage_return"):
            tail = f"(约占初始资金 {_share_text(attr['missing_slippage_return'])})"
        lines.append(
            f"- 成交口径:{ex['open_auction_fills']} 笔为集合竞价成交(次日开盘价,**未计滑点**),"
            f"{ex.get('bar_fills', 0)} 笔为 bar 内成交(收盘价,已计滑点);"
            f"按平台 {float(ex.get('slippage_rate') or 0.0):.1%} 滑点口径,集合竞价部分应再扣减约 "
            f"{float(ex.get('missing_slippage') or 0.0):.0f} 元{tail}"
        )
    lines.append("")
    return "\n".join(lines)
