"""次日开盘成交示例:收盘后算信号,次日集合竞价下单(双均线择时)。

日线回测里想做到「今天收盘出信号、明天开盘成交」,不能靠 matching_type=next_bar
(rqalpha 6.5.0 在日线频率下会把它静默改回 current_bar,仍是当日收盘成交),
正确写法是把"算信号"和"下单"拆到两个生命周期函数:

- handle_bar(收盘后):只用截至当前 bar 的数据算信号,把目标仓位记到 context.pending;
- open_auction(次日开盘前):把 pending 变成订单,不读 bar_dict(此时当日行情未发生)。

成本口径提示:rqalpha 的集合竞价撮合按当日开盘价成交且**不计滑点**
(mod/rqalpha_mod_sys_simulation/matcher/base.py 的 _get_execution_price),校验会给出
WARNING(ast.open_auction_no_slippage),归因诊断会估算少计的滑点金额。
与 strategies/demo_ma_cross.py(当日收盘价成交、计 0.2% 滑点)对比时注意口径差异。
"""

from rqalpha.const import POSITION_DIRECTION


def init(context):
    context.s1 = "000001.XSHE"
    context.fast = 5
    context.slow = 20
    context.pending = None


def handle_bar(context, bar_dict):
    prices = history_bars(context.s1, context.slow + 2, "1d", "close")
    if prices is None or len(prices) < context.slow:
        return
    ma_fast = prices[-context.fast:].mean()
    ma_slow = prices[-context.slow:].mean()

    pos = context.portfolio.get_position(context.s1, POSITION_DIRECTION.LONG)
    if ma_fast > ma_slow and pos.quantity == 0:
        context.pending = 0.9   # 金叉:次日开盘买入
    elif ma_fast < ma_slow and pos.quantity > 0:
        context.pending = 0.0   # 死叉:次日开盘清仓


def open_auction(context, bar_dict):
    if context.pending is not None:
        order_target_percent(context.s1, context.pending)
        context.pending = None
