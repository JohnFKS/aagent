"""交易日历(结构移植自 mootdxPlus.calendar.TradingCalendar,MIT)。

来源:BiomancerGame/mootdxPlus,Copyright (c) 2017 mootdx。
改造点:
- 不再用 mini-racer/混淆 JS 抓取节假日(重依赖且脆弱);
- ``days`` 或 ``loader`` 二选一,loader 由调用方注入(bundle / 数据源 / 官方日历);
- 用本项目的 :class:`TTLCache` 做单调时钟缓存;
- 边界日查询显式抛 ValueError,绝不返回"最近的一天"冒充结果。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from aquant.data.ttl_cache import TTLCache

__all__ = ["TradingCalendar"]


class TradingCalendar:
    """只处理交易日集合的轻量日历:归一化、查询、前后交易日与 TTL 缓存。"""

    def __init__(
        self,
        days: Iterable[Any] | None = None,
        loader: Callable[[], pd.DataFrame] | None = None,
        *,
        ttl: float | None = 3600.0,
    ) -> None:
        if days is not None and loader is not None:
            raise ValueError("days 与 loader 只能二选一")
        if days is None and loader is None:
            raise ValueError("必须提供 days 或 loader")
        self._loader = loader
        self._days_arg = days
        self._cache = TTLCache(default_ttl=ttl)

    @classmethod
    def from_bundle(cls, bundle: str | Path, *, ttl: float | None = 3600.0) -> "TradingCalendar":
        bundle = Path(bundle)

        def load() -> pd.DataFrame:
            raw = np.load(bundle / "trading_dates.npy")
            return pd.DataFrame({
                "date": [f"{int(v):08d}" for v in raw]
            })

        return cls(loader=load, ttl=ttl)

    @staticmethod
    def _normalize_date(value: Any) -> date:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        try:
            return pd.to_datetime(str(value)).date()
        except (TypeError, ValueError) as exc:
            raise ValueError(f"无法识别日期 {value!r}") from exc

    def _normalize_days(self, frame: pd.DataFrame) -> pd.DataFrame:
        if "date" not in frame.columns:
            raise ValueError("交易日历必须有 date 列")
        out = frame[["date"]].copy()
        out["date"] = pd.to_datetime(out["date"], errors="coerce")
        out = out.dropna(subset=["date"]).drop_duplicates("date").sort_values("date")
        out["date"] = out["date"].dt.date
        return out.reset_index(drop=True)

    def days(self) -> pd.DataFrame:
        return self._cache.get_or_set("trading-days", self._load_days)

    def _load_days(self) -> pd.DataFrame:
        raw = self._loader() if self._loader is not None else pd.DataFrame({"date": list(self._days_arg or [])})
        if not isinstance(raw, pd.DataFrame):
            raise RuntimeError("交易日历 loader 必须返回 DataFrame")
        return self._normalize_days(raw)

    def trading_days(self, start: Any, end: Any) -> list[date]:
        s, e = self._normalize_date(start), self._normalize_date(end)
        if s > e:
            raise ValueError(f"起始日 {s} 晚于结束日 {e}")
        days = self.days()["date"]
        return [d for d in days if s <= d <= e]

    def is_trading_day(self, day: Any) -> bool:
        return self._normalize_date(day) in set(self.days()["date"])

    def previous_trading_day(self, day: Any, *, include_current: bool = False) -> date:
        target = self._normalize_date(day)
        candidates = [d for d in self.days()["date"] if d < target or (include_current and d == target)]
        if not candidates:
            raise ValueError(f"{target} 之前没有交易日历数据")
        return max(candidates)

    def next_trading_day(self, day: Any, *, include_current: bool = False) -> date:
        target = self._normalize_date(day)
        candidates = [d for d in self.days()["date"] if d > target or (include_current and d == target)]
        if not candidates:
            raise ValueError(f"{target} 之后没有交易日历数据")
        return min(candidates)

    def latest(self) -> date:
        days = self.days()["date"]
        if len(days) == 0:
            raise ValueError("交易日历为空")
        return max(days)
