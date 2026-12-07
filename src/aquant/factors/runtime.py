"""策略侧因子调用助手:把 history_bars 结果交给注册因子,不引入任何新数据源。

策略代码里只允许用"截至当前交易日"的 bar(由 RQAlpha history_bars 保证),
本模块不做时间旅行,也不会读取 bundle 之外的文件;因此与 Layer1 未来函数防线一致。
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any, Iterable, Mapping, Sequence

from aquant.factors.base import FactorInput
from aquant.factors.registry import FactorRegistry

__all__ = ["default_registry", "factor_value", "factor_values"]


@lru_cache(maxsize=1)
def default_registry() -> FactorRegistry:
    """默认 YAML 注册表(进程内缓存;策略子进程首次调用时加载一次)。"""
    return FactorRegistry.from_yaml()


def _input(
    closes: Sequence[float],
    volumes: Sequence[float] | None,
    benchmark: Sequence[float] | None,
    date: str | None,
) -> FactorInput:
    return FactorInput(close=closes, volume=volumes, benchmark=benchmark, date=date)


def factor_value(
    name: str,
    closes: Sequence[float],
    *,
    volumes: Sequence[float] | None = None,
    benchmark: Sequence[float] | None = None,
    date: str | None = None,
    registry: FactorRegistry | None = None,
) -> float | None:
    """计算单个因子;历史不足/因子未启用返回 None,不抛异常阻断策略。

    ``closes`` 通常来自 ``history_bars(oid, count, '1d', 'close')``(索引 0 最早)。
    """
    factor = (registry or default_registry()).get(name)
    if factor is None:
        return None
    return factor(_input(closes, volumes, benchmark, date))


def factor_values(
    names: Iterable[str],
    closes: Sequence[float],
    *,
    volumes: Sequence[float] | None = None,
    benchmark: Sequence[float] | None = None,
    date: str | None = None,
    registry: FactorRegistry | None = None,
) -> dict[str, float | None]:
    reg = registry or default_registry()
    data = _input(closes, volumes, benchmark, date)
    return {name: (reg.get(name)(data) if reg.get(name) else None) for name in names}


def as_mapping(values: Mapping[str, Any]) -> dict[str, float | None]:
    """归一化因子结果给报告/策略使用(None 保留,不伪造 0)。"""
    return {str(k): (float(v) if v is not None else None) for k, v in values.items()}
