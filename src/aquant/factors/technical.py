"""日频技术因子:全部只吃截至当前交易日的数据,数值可手算复核。

口径写在每个类 docstring 里;任何输入不足或非法都返回 None(旁路增强,不影响策略)。
"""
from __future__ import annotations

import math

from aquant.factors.base import BaseFactor, FactorInput, _numbers

__all__ = [
    "MAFactor", "MACDFactor", "RSIFactor", "VolatilityFactor",
    "VolumeRatioFactor", "RelativeStrengthFactor",
]


def ema(values: list[float], span: int) -> list[float]:
    """标准指数均线:首值种子,alpha = 2/(span+1)。独立可手算,供 MACD 复用。"""
    if span <= 0 or not values:
        return []
    alpha = 2.0 / (span + 1)
    out = [values[0]]
    for value in values[1:]:
        out.append(out[-1] + alpha * (value - out[-1]))
    return out


def _returns(closes: list[float]) -> list[float]:
    return [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes)) if closes[i - 1]]


class MAFactor(BaseFactor):
    """简单均线:最近 window 根收盘价的算术平均。lookback = window。"""

    factor_type = "ma"

    def __init__(self, window: int = 5, **kwargs) -> None:
        super().__init__(window=window, **kwargs)
        self.window = int(window)
        self.name = kwargs.get("name") or f"ma{self.window}"

    @property
    def lookback(self) -> int:
        return max(1, self.window)

    def calculate(self, data: FactorInput) -> float | None:
        closes = _numbers(data.close)
        if len(closes) < self.lookback:
            return None
        return sum(closes[-self.window:]) / self.window


class VolatilityFactor(BaseFactor):
    """收益率波动:最近 window 个日收益率的总体标准差(ddof=0)。lookback = window+1。"""

    factor_type = "volatility"

    def __init__(self, window: int = 20, **kwargs) -> None:
        super().__init__(window=window, **kwargs)
        self.window = int(window)
        self.name = kwargs.get("name") or f"vol{self.window}"

    @property
    def lookback(self) -> int:
        return max(2, self.window + 1)

    def calculate(self, data: FactorInput) -> float | None:
        closes = _numbers(data.close)
        rets = _returns(closes)[-self.window:]
        if len(closes) < self.lookback or len(rets) < self.window:
            return None
        mean = sum(rets) / len(rets)
        return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))


class RSIFactor(BaseFactor):
    """Wilder RSI:平均涨/跌幅用 (prev*(n-1)+current)/n 递推;全涨 100、全跌 0。"""

    factor_type = "rsi"

    def __init__(self, period: int = 14, **kwargs) -> None:
        super().__init__(period=period, **kwargs)
        self.period = int(period)
        self.name = kwargs.get("name") or f"rsi{self.period}"

    @property
    def lookback(self) -> int:
        return max(2, self.period + 1)

    def calculate(self, data: FactorInput) -> float | None:
        closes = _numbers(data.close)
        if len(closes) < self.lookback:
            return None
        diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        gains = [max(d, 0.0) for d in diffs]
        losses = [max(-d, 0.0) for d in diffs]
        n = self.period
        avg_gain = sum(gains[:n]) / n
        avg_loss = sum(losses[:n]) / n
        for gain, loss in zip(gains[n:], losses[n:]):
            avg_gain = (avg_gain * (n - 1) + gain) / n
            avg_loss = (avg_loss * (n - 1) + loss) / n
        if avg_loss == 0:
            return 100.0 if avg_gain > 0 else 50.0
        if avg_gain == 0:
            return 0.0
        rs = avg_gain / avg_loss
        return 100 - 100 / (1 + rs)


class MACDFactor(BaseFactor):
    """MACD 柱:DIF = EMA(fast) - EMA(slow),DEA = EMA(DIF, signal),柱 = DIF - DEA。

    与通达信 ×2 口径不同,这里用未放大的差值;在报告里明确口径,避免跨系统误比。
    """

    factor_type = "macd"

    def __init__(self, fast: int = 12, slow: int = 26, signal: int = 9, **kwargs) -> None:
        super().__init__(fast=fast, slow=slow, signal=signal, **kwargs)
        self.fast, self.slow, self.signal = int(fast), int(slow), int(signal)
        self.name = kwargs.get("name") or "macd"

    @property
    def lookback(self) -> int:
        # DIF 由两条 EMA 逐点相减得到,DEA 可在 DIF 序列上直接递推;
        # 最少需要 slow 根收盘价,而非 slow+signal。
        return max(2, self.slow)

    def calculate(self, data: FactorInput) -> float | None:
        closes = _numbers(data.close)
        if len(closes) < self.lookback or self.fast >= self.slow:
            return None
        dif = [f - s for f, s in zip(
            ema(closes, self.fast), ema(closes, self.slow)
        )]
        dea = ema(dif, self.signal)
        return dif[-1] - dea[-1]


class VolumeRatioFactor(BaseFactor):
    """量能比:当日成交量 / 最近 window 根(含当日)均量。lookback = window。"""

    factor_type = "volume_ratio"

    def __init__(self, window: int = 20, **kwargs) -> None:
        super().__init__(window=window, **kwargs)
        self.window = int(window)
        self.name = kwargs.get("name") or f"vr{self.window}"

    @property
    def lookback(self) -> int:
        return max(1, self.window)

    def calculate(self, data: FactorInput) -> float | None:
        volumes = _numbers(data.volume)
        if len(volumes) < self.lookback:
            return None
        window = volumes[-self.window:]
        mean = sum(window) / len(window)
        return volumes[-1] / mean if mean else None


class RelativeStrengthFactor(BaseFactor):
    """相对强弱:标的 window 日收益 - 基准 window 日收益(等区间、不复权口径一致)。"""

    factor_type = "relative_strength"

    def __init__(self, window: int = 20, **kwargs) -> None:
        super().__init__(window=window, **kwargs)
        self.window = int(window)
        self.name = kwargs.get("name") or f"rs{self.window}"

    @property
    def lookback(self) -> int:
        return max(2, self.window + 1)

    def calculate(self, data: FactorInput) -> float | None:
        closes = _numbers(data.close)
        bench = _numbers(data.benchmark)
        if len(closes) < self.lookback or len(bench) != len(closes):
            return None
        base, bbase = closes[-self.window - 1], bench[-self.window - 1]
        if not base or not bbase:
            return None
        return (closes[-1] / base - 1) - (bench[-1] / bbase - 1)
