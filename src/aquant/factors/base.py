"""因子引擎的公共契约。

因子是**纯函数**:只接受截至当前交易日的输入(``FactorInput``),不访问网络、
不读策略外部的"今天"数据,不接触未来 bar。这样从接口层就满足 PIT 语义,
与平台的 Layer1 未来函数防线一致。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Sequence

__all__ = ["FactorInput", "BaseFactor"]


@dataclass(frozen=True)
class FactorInput:
    """归一化因子输入:索引 0 最早、末尾为当前交易日(不得含未来数据)。

    close      收盘价序列(必填);
    volume     成交量序列(可选,量能类因子需要);
    benchmark  同长度基准收盘价序列(可选,相对强弱因子需要);
    date       当前交易日(PIT 语义的唯一时间锚:财务字段按公告日 <= date 取数);
    dates      每根 bar 的日期(可选,提供后可用 as_of 严格截断未来数据);
    oid        合约代码(可选,财务/基本面因子的定位键)。
    """

    close: Sequence[float]
    volume: Sequence[float] | None = None
    benchmark: Sequence[float] | None = None
    date: str | None = None
    dates: Sequence[str] | None = None
    oid: str | None = None

    def as_of(self, date: str) -> "FactorInput":
        """按日期截断到 date(含),从接口层杜绝未来 bar 泄漏。

        未提供 dates 时无法判断先后,原样返回——调用方有责任保证输入已截断。
        """
        if not self.dates:
            return self
        keep = [i for i, d in enumerate(self.dates) if str(d) <= date]
        if len(keep) == len(self.dates):
            return self
        def take(seq: Sequence[Any] | None) -> Sequence[Any] | None:
            return [seq[i] for i in keep] if seq is not None else None
        return FactorInput(
            close=take(self.close), volume=take(self.volume),
            benchmark=take(self.benchmark), date=date, dates=take(self.dates),
            oid=self.oid,
        )


class BaseFactor(ABC):
    """所有因子的基类:构造参数 + 最少历史长度 + 纯计算。"""

    name: str = ""
    factor_type: str = ""

    def __init__(self, **params: Any) -> None:
        self.params = params

    @property
    @abstractmethod
    def lookback(self) -> int:
        """计算一次需要的最少 bar 数(不含未来)。"""

    @abstractmethod
    def calculate(self, data: FactorInput) -> float | None:
        """历史不足或输入非法时返回 None,绝不抛异常阻断策略。"""

    def __call__(self, data: FactorInput) -> float | None:
        return self.calculate(data)

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.factor_type,
            "params": dict(self.params),
            "lookback": self.lookback,
        }


def _numbers(values: Sequence[Any] | None) -> list[float]:
    """宽松取数:非有限值剔除,避免 NaN 进入因子口径。"""
    if values is None:
        return []
    import math

    out: list[float] = []
    for value in values:
        try:
            v = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            out.append(v)
    return out
