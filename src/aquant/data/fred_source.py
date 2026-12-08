"""FRED 宏观数据源(支持 revision vintage,防未来函数)。

**反未来函数原则**:FRED 大量序列会被事后修订。``series()`` 走公开的
``fredgraph.csv``(永远是*最新修订值*),只能用于展示/研究,**不得**喂给历史
决策点 —— 2020 年的策略不能读到 2023 年才修订出来的 GDP 数值。历史回测请用
``observations_as_of(series_id, as_of)``:它向 FRED API 传 ``vintage_date=as_of``,
返回"截至 as_of 当日所知的数值"。``vintages()`` 列出可用修订版本供审计。

网络层可注入:``get(url) -> bytes/str/response/dict`` 可调用对象或 httpx.Client;
也可用 ``get=`` 关键字显式注入。构造/导入阶段不发任何请求。CSV 端点无需密钥;
``vintages`` / ``observations_as_of`` 需要 ``api_key=`` 或环境变量 ``FRED_API_KEY``。
"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Callable
from typing import Any

import numpy as np
import pandas as pd
from urllib.parse import urlencode

__all__ = ["FredSource"]

_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
_API_URL = "https://api.stlouisfed.org/fred"


def _day(value: Any) -> str:
    return pd.Timestamp(value).strftime("%Y-%m-%d")


class FredSource:
    """FRED 宏观数据源。

    :param api_key: FRED API key;缺省读 ``FRED_API_KEY``(仅 API 端点需要)
    :param client: httpx.Client 或 ``get(url)`` 可调用对象(离线测试注入)
    :param get: ``client`` 的别名,明确表达注入点
    """

    CSV_URL = _CSV_URL
    API_URL = _API_URL

    def __init__(
        self,
        *,
        api_key: str | None = None,
        client: Any | None = None,
        get: Callable[[str], Any] | None = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("FRED_API_KEY")
        self._get_fn: Callable[[str], Any] | None = None
        self._client: Any = None
        self._owns_client = False
        if callable(get):
            self._get_fn = get
        elif callable(client):
            self._get_fn = client
        elif client is not None:
            self._client = client

    # ---- 网络层 ------------------------------------------------------------
    def _http(self) -> Any:
        if self._client is None:
            import httpx

            self._client = httpx.Client(timeout=30.0)
            self._owns_client = True
        return self._client

    def get(self, url: str) -> Any:
        """唯一的出网点(离线测试可替换)。"""
        if self._get_fn is not None:
            return self._get_fn(url)
        response = self._http().get(url)
        if hasattr(response, "raise_for_status"):
            response.raise_for_status()
        return response

    @staticmethod
    def _to_text(raw: Any) -> str:
        if isinstance(raw, str):
            return raw
        if isinstance(raw, (bytes, bytearray)):
            return bytes(raw).decode("utf-8-sig", errors="replace")
        if hasattr(raw, "text"):
            return str(raw.text)
        raise RuntimeError(f"FRED 返回内容无法解码:{type(raw)!r}")

    def _get_text(self, url: str) -> str:
        return self._to_text(self.get(url))

    def _get_json(self, url: str) -> dict:
        raw = self.get(url)
        if isinstance(raw, dict):
            return raw
        return json.loads(self._to_text(raw))

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None
            self._owns_client = False

    # ---- 公开接口 ----------------------------------------------------------
    def _require_key(self) -> str:
        if not self.api_key:
            raise ValueError(
                "FRED API 缺少 api_key:请传入 api_key='...' 或设置环境变量 FRED_API_KEY"
            )
        return str(self.api_key)

    @staticmethod
    def _frame(rows: list[dict]) -> pd.DataFrame:
        """FRED observations → date 索引 + value 列('.'/空 视为 NaN)。"""
        dates = pd.to_datetime([r.get("date") for r in rows], errors="coerce")
        values = pd.to_numeric(
            pd.Series([r.get("value") for r in rows], dtype=object).replace({".": np.nan, "": np.nan}),
            errors="coerce",
        )
        out = pd.DataFrame({"value": values.to_numpy(dtype=float)}, index=pd.DatetimeIndex(dates, name="date"))
        out = out[~out.index.isna()]
        return out[~out.index.duplicated(keep="last")].sort_index()

    def series(self, series_id: str, start: str | None = None, end: str | None = None) -> pd.DataFrame:
        """CSV 端点取序列(最新修订值,**仅供展示**,不可用于历史决策)。

        :returns: DatetimeIndex(名为 date) + 单列 ``value``(float)
        """
        if not series_id:
            raise ValueError("series_id 不能为空")
        params: dict[str, str] = {"id": str(series_id)}
        if start is not None:
            params["cosd"] = _day(start)
        if end is not None:
            params["coed"] = _day(end)
        url = f"{self.CSV_URL}?{urlencode(params)}"
        df = pd.read_csv(io.StringIO(self._get_text(url)))
        if df.empty or len(df.columns) < 2:
            return pd.DataFrame(
                {"value": pd.Series(dtype=float)},
                index=pd.DatetimeIndex([], name="date"),
            )
        date_col = next(
            (c for c in ("observation_date", "DATE", "date") if c in df.columns),
            df.columns[0],
        )
        value_col = str(series_id) if str(series_id) in df.columns else df.columns[1]
        rows = [
            {"date": d, "value": v}
            for d, v in zip(df[date_col], df[value_col], strict=False)
        ]
        return self._frame(rows)

    def vintages(self, series_id: str) -> list[dict]:
        """列出该序列的修订版本(需 FRED API key)。"""
        if not series_id:
            raise ValueError("series_id 不能为空")
        params = {
            "series_id": str(series_id),
            "api_key": self._require_key(),
            "file_type": "json",
        }
        url = f"{self.API_URL}/series/vintages?{urlencode(params)}"
        data = self._get_json(url)
        if not isinstance(data, dict):
            raise RuntimeError(f"FRED vintages 返回格式异常:{type(data)!r}")
        return list(data.get("vintages") or [])

    def observations_as_of(
        self,
        series_id: str,
        as_of: str,
        start: str | None = None,
        end: str | None = None,
    ) -> pd.DataFrame:
        """取"截至 as_of 当日可知"的观测值,避免修订值造成的未来函数。

        ``vintage_date`` 是关键参数:FRED 会返回该修订版本下的历史值,
        而不是今天的最新值。历史决策点请传入当时的决策日期。
        """
        if not series_id:
            raise ValueError("series_id 不能为空")
        params = {
            "series_id": str(series_id),
            "api_key": self._require_key(),
            "file_type": "json",
            "vintage_date": _day(as_of),
        }
        if start is not None:
            params["observation_start"] = _day(start)
        if end is not None:
            params["observation_end"] = _day(end)
        url = f"{self.API_URL}/series/observations?{urlencode(params)}"
        data = self._get_json(url)
        if not isinstance(data, dict):
            raise RuntimeError(f"FRED observations 返回格式异常:{type(data)!r}")
        return self._frame(list(data.get("observations") or []))
