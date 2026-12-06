"""tests/agents 专用 stub:可控输出的 FakeLLM 与固定指标的 StubRunner。

仅用于测试(不走网络、不走 RQAlpha);tests/api 通过其 conftest.py 复用本模块。
"""

from __future__ import annotations

from typing import Any

# 通过 Layer 1 校验的合规策略(与 DeterministicLLM 模板同构)
GOOD_CODE = '''\
def init(context):
    context.s1 = "000001.XSHE"
    context.fast = 5
    context.slow = 20

def handle_bar(context, bar_dict):
    prices = history_bars(context.s1, context.slow + 2, "1d", "close")
    if prices is None or len(prices) < context.slow:
        return
    ma_fast = prices[-context.fast:].mean()
    ma_slow = prices[-context.slow:].mean()
    from rqalpha.const import POSITION_DIRECTION

    pos = context.portfolio.get_position(context.s1, POSITION_DIRECTION.LONG)
    if ma_fast > ma_slow and pos.quantity == 0:
        order_target_percent(context.s1, 0.9)
    elif ma_fast < ma_slow and pos.quantity > 0:
        order_target_percent(context.s1, 0.0)
'''

# 含 .shift(-1) 未来函数的坏策略(首次生成用来触发校验-重试)
BAD_CODE = '''\
def init(context):
    context.s1 = "000001.XSHE"

def handle_bar(context, bar_dict):
    prices = history_bars(context.s1, 20, "1d", "close")
    tomorrow = prices.shift(-1)[0]
    if tomorrow > prices[-1]:
        order_shares(context.s1, 100)
'''

# 坏代码的围栏包裹版本(模拟 LLM 真实输出格式)
FENCED_BAD_CODE = "```python\n" + BAD_CODE + "\n```"


class StubRunner:
    """固定指标的 stub 回测执行器,签名满足 agents.backtest_agent.Runner 协议。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run(self, code: str, start: str, end: str, **kw: Any) -> dict[str, Any]:
        """记录调用并返回固定的 summary(测试断言用)。"""
        self.calls.append({"code": code, "start": start, "end": end, "kw": kw})
        return {
            "summary": {
                "annualized_returns": 0.12,
                "max_drawdown": -0.08,
                "sharpe": 1.1,
                "turnover": 2.0,
                "total_returns": 0.15,
            }
        }


# 归因链路测试数据:净值曲线含一段 1,020,000 → 900,000(≈ -11.8%)的回撤,
# 2024-01-03 见顶、2024-01-04 见底、2024-01-08 修复;成交明细为 6 笔已平仓交易
# (3 亏 3 赚),最差一笔 000001.XSHE:10.2 买入 1000 股、9.0 卖出,
# 盈亏 =(9.0 - 10.2)× 1000 - 买入佣金 5 - (卖出佣金 5 + 印花税 9)= -1219 元。
ATTR_PORTFOLIO = [
    {"date": "2024-01-02", "total_value": 1_000_000.0},
    {"date": "2024-01-03", "total_value": 1_020_000.0},
    {"date": "2024-01-04", "total_value": 900_000.0},
    {"date": "2024-01-05", "total_value": 940_000.0},
    {"date": "2024-01-08", "total_value": 1_030_000.0},
]
ATTR_MAX_DRAWDOWN = 900_000.0 / 1_020_000.0 - 1  # ≈ -0.1176


def _fill(day: str, oid: str, side: str, price: float, qty: int, tax: float = 0.0) -> dict[str, Any]:
    return {"datetime": day, "order_book_id": oid, "side": side, "last_price": price,
            "last_quantity": qty, "commission": 5.0, "tax": tax}


ATTR_TRADES = [
    # 亏损三笔:-1219 / -624.4 / -269.75(已实现亏损合计 2113.15,最差 3 笔即全部亏损)
    _fill("2024-01-02", "000001.XSHE", "BUY", 10.2, 1000),
    _fill("2024-01-04", "000001.XSHE", "SELL", 9.0, 1000, tax=9.0),
    _fill("2024-01-02", "600000.XSHG", "BUY", 50.0, 300),
    _fill("2024-01-05", "600000.XSHG", "SELL", 48.0, 300, tax=14.4),
    _fill("2024-01-03", "000002.XSHE", "BUY", 20.0, 500),
    _fill("2024-01-05", "000002.XSHE", "SELL", 19.5, 500, tax=9.75),
    # 盈利三笔:+1572.8 / +1150.4 / +469.5
    _fill("2024-01-02", "600519.XSHG", "BUY", 100.0, 200),
    _fill("2024-01-05", "600519.XSHG", "SELL", 108.0, 200, tax=17.2),
    _fill("2024-01-03", "000858.XSHE", "BUY", 30.0, 400),
    _fill("2024-01-08", "000858.XSHE", "SELL", 33.0, 400, tax=39.6),
    _fill("2024-01-04", "601318.XSHG", "BUY", 40.0, 500),
    _fill("2024-01-08", "601318.XSHG", "SELL", 41.0, 500, tax=20.5),
]
ATTR_WORST_TRADE_PNL = -1219.0
ATTR_GROSS_LOSS = 1219.0 + 624.4 + 269.75  # 2113.15


class PortfolioStubRunner(StubRunner):
    """带净值曲线与成交明细的 stub runner(供归因链路测试;回测主链路数据口径不变)。"""

    def run(self, code: str, start: str, end: str, **kw: Any) -> dict[str, Any]:
        out = super().run(code, start, end, **kw)
        out.update({
            "portfolio": [dict(p) for p in ATTR_PORTFOLIO],
            "trades": [dict(t) for t in ATTR_TRADES],
            "verdict": None,
            "unsafe": False,
        })
        return out


class ScriptedLLM:
    """按脚本顺序返回输出的 FakeLLM;记录 (system, user) 供断言重试 prompt。"""

    def __init__(self, outputs: list[str]) -> None:
        self.outputs = list(outputs)
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        if not self.outputs:
            raise AssertionError("LLM 被调用次数超出脚本预期(可能存在多余的重试)")
        return self.outputs.pop(0)


class ConstantLLM:
    """永远返回同一文案的 FakeLLM(用于重试耗尽 / 解析失败场景)。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        return self.text
