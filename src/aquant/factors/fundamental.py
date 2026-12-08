"""基本面因子:按**公告日**做 PIT 取数,坚决不用报告期末日期当可用日。

视频里的原话:"2025 年年报报告期是 12 月 31 号,公告日可能是 2026 年 4 月,
你在 1 月就用上它,那就是未来函数。财务数据按公告日对齐,这是纪律,不是优化。"

``FinancialFieldFactor`` 只接受 ``FactorInput.date``(当前交易日)作为时间锚,
经 ``aquant.data.fundamentals.fundamentals_as_of`` 取 ``ann_date <= date`` 的
最新一条记录。输入里的未来 bar 即使混进来也影响不到财务字段。
"""

from __future__ import annotations

from typing import Any

from aquant.data.fundamentals import FinancialStore, fundamentals_as_of
from aquant.factors.base import BaseFactor, FactorInput

__all__ = ["FinancialFieldFactor"]


class FinancialFieldFactor(BaseFactor):
    """把财务字段直接暴露成因子(默认值缺失时返回 None,不阻断策略)。

    参数::

        field    字段名(如 roe / eps / revenue)
        oid      合约代码;缺省取 FactorInput.oid
        store    FinancialStore 实例;缺省指向 ~/.aquant/fundamentals
        records   直接传入 FinancialRecord 序列(优先于 store,便于离线测试)

    时间锚永远是 ``data.date``;没有 date 时返回 None —— 宁可不算,也不猜。
    """

    name = "financial_field_pit"
    factor_type = "financial_field"

    def __init__(
        self,
        field: str,
        *,
        oid: str | None = None,
        store: FinancialStore | None = None,
        records: Any = None,
        **params: Any,
    ) -> None:
        if not field:
            raise ValueError("financial_field 因子必须指定 field")
        super().__init__(field=field, oid=oid, **params)
        self.field = field
        self.oid = oid
        self._store = store
        self._records = records

    @property
    def lookback(self) -> int:
        """财务字段不依赖行情历史长度(可用日完全由公告日决定)。"""
        return 0

    def calculate(self, data: FactorInput) -> float | None:
        if not data.date:
            return None
        oid = self.oid or data.oid
        if not oid:
            return None
        source = self._records if self._records is not None else (self._store or FinancialStore())
        row = fundamentals_as_of(source, data.date, oid=oid, fields=(self.field,))
        if not row:
            return None
        value = row.get(self.field)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
