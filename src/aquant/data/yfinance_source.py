"""Yahoo Finance chart v8 海外行情源(美/港股,实现 BarSource 协议,仅供研究)。

**口径与限制(重要)**:
- 只走 Yahoo 公开 chart v8 端点 ``/v8/finance/chart/<symbol>``,
  ``period1/period2`` 为 UTC epoch 秒,``interval=1d``,``events=div,splits``;
- **时区假设**:美股按 ``America/New_York``、``.HK`` 港股按 ``Asia/Hong_Kong``
  解释时间戳,转换为*交易所当地自然日*后再去掉时区信息(naive date)。
  因此同一 UTC 时刻在两地可能落在不同的自然日 —— 这是有意的:日线按当地
  交易日 labeling,不能先把 UTC 日期当交易日(会导致跨日错位);
- ``adjclose`` 为 Yahoo 自身的前复权收盘,因子 ``factor = adjclose / close``。
  正常因子随时间**非递减**并在最新日期趋近 1;本源对"因子随时间下降"和
  "非事件日跳变 >1%" 只写入 ``self.warnings``,不篡改原始数值(拆股日因子
  本就会有大跳变,应结合 events 核对);
- Yahoo 不提供成交额,``total_turnover`` 用 ``close * volume`` 近似(文档化假设);
- Yahoo 无 A 股意义的停牌/ST 字段 → ``suspended_days``/``st_days`` 恒为空;
- 默认 oid 就是 Yahoo symbol;只有显式传 ``oids={'AAPL': '000001.XSHE'}``
  这类映射时才伪装成 A 股风格 oid(用于与本地管线对齐),不做自动猜测。

网络层可注入:``client`` 可为 ``fetch_json(url) -> dict`` 可调用对象或 httpx.Client;
也可用 ``fetch_json=`` 关键字显式注入。构造/导入阶段不发任何请求。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from urllib.parse import quote, urlencode

import numpy as np
import pandas as pd

from aquant.data.provider import DAILY_COLUMNS

__all__ = ["YFinanceSource"]

_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/"
_DIVIDEND_COLUMNS = [
    "book_closure_date", "announcement_date", "dividend_cash_before_tax",
    "ex_dividend_date", "payable_date", "round_lot",
]
_SPLIT_COLUMNS = ["ex_date", "split_factor"]

# 各市场的交易日历时区(仅用于把 epoch 时间戳落回当地交易日)
_US_TZ = "America/New_York"
_HK_TZ = "Asia/Hong_Kong"
_MAX_FACTOR_JUMP = 0.01


def _tz_of(symbol: str) -> str:
    text = str(symbol).strip().upper()
    return _HK_TZ if text.endswith((".HK", ".HKG")) or text.startswith("HK.") else _US_TZ


def _epoch_to_local_date(value: object, tz: str) -> pd.Timestamp:
    """epoch 秒(或 ISO 字符串) → 交易所当地自然日(naive,已 normalize)。"""
    if value is None:
        return pd.NaT
    try:
        number = float(value)
    except (TypeError, ValueError):
        return pd.to_datetime(str(value), errors="coerce").normalize()
    if number > 1e11:  # 容错:毫秒时间戳
        number /= 1000.0
    ts = pd.to_datetime(number, unit="s", utc=True)
    return ts.tz_convert(tz).tz_localize(None).normalize()


class YFinanceSource:
    """Yahoo chart v8 日线源。

    :param symbols: Yahoo 代码列表,如 ``['AAPL', '0700.HK']``
    :param start/end: ``'YYYY-MM-DD'``(含端点)
    :param client: ``fetch_json(url) -> dict`` 或 httpx.Client(离线测试注入)
    :param oids: 可选 ``{symbol: oid}`` 映射,只有在显式给出时才生成 A 股风格 oid
    :param fetch_json: ``client`` 的别名(明确表达注入点)
    """

    CHART_URL = _CHART_URL

    def __init__(
        self,
        symbols: Sequence[str],
        start: str,
        end: str,
        *,
        client: Any | None = None,
        oids: Mapping[str, str] | None = None,
        fetch_json: Callable[[str], Any] | None = None,
    ) -> None:
        inputs = [str(s).strip() for s in (symbols or []) if str(s).strip()]
        if not inputs:
            raise ValueError("symbols 不能为空,如 ['AAPL', '0700.HK']")
        self.start, self.end = pd.Timestamp(start), pd.Timestamp(end)
        if self.start >= self.end:
            raise ValueError(f"start({start}) 必须早于 end({end})")
        self.symbols = inputs
        mapping = dict(oids or {})
        self.oids = [str(mapping.get(s, s)) for s in inputs]
        self._by_oid = {oid: sym for sym, oid in zip(inputs, self.oids)}
        self._timezones = {sym: _tz_of(sym) for sym in inputs}

        self._fetch_fn: Callable[[str], Any] | None = None
        self._client: Any = None
        self._owns_client = False
        if callable(fetch_json):
            self._fetch_fn = fetch_json
        elif callable(client):
            self._fetch_fn = client
        elif client is not None:
            self._client = client

        self.warnings: list[str] = []
        self._daily: dict[str, pd.DataFrame] = {}
        self._factor: dict[str, pd.Series] = {}
        self._dividends: dict[str, pd.DataFrame] = {}
        self._splits: dict[str, pd.DataFrame] = {}
        self._loaded: set[str] = set()

    # ---- 网络层 ------------------------------------------------------------
    def _http(self) -> Any:
        if self._client is None:
            import httpx

            self._client = httpx.Client(timeout=30.0)
            self._owns_client = True
        return self._client

    def chart_url(self, symbol: str) -> str:
        """构造 chart v8 URL(period1/period2 为 UTC epoch 秒,逗号不转义)。"""
        p1 = int(pd.Timestamp(self.start, tz="UTC").timestamp())
        p2 = int(pd.Timestamp(self.end + pd.Timedelta(days=1), tz="UTC").timestamp()) - 1
        params = {"period1": p1, "period2": p2, "interval": "1d", "events": "div,splits"}
        return f"{self.CHART_URL}{quote(symbol, safe='.-^')}?{urlencode(params, safe=',')}"

    def fetch_json(self, url: str) -> dict:
        """唯一的出网点;注入的 callable/client 在构造阶段不会被调用。"""
        if self._fetch_fn is not None:
            raw = self._fetch_fn(url)
        else:
            response = self._http().get(url)
            if hasattr(response, "raise_for_status"):
                response.raise_for_status()
            raw = response.json() if hasattr(response, "json") else response
        if isinstance(raw, (str, bytes, bytearray)):
            raw = json.loads(raw)
        if not isinstance(raw, dict):
            raise RuntimeError(f"Yahoo chart 返回格式无法识别:{type(raw)!r}")
        return raw

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None
            self._owns_client = False

    # ---- BarSource 协议 ----------------------------------------------------
    @property
    def order_book_ids(self) -> list[str]:
        return list(self.oids)

    def instruments(self) -> list[dict]:
        out: list[dict] = []
        for oid, symbol in self._by_oid.items():
            self._load(oid)
            df = self._daily[oid]
            listed = (
                df.index[0].strftime("%Y-%m-%d") if not df.empty
                else self.start.strftime("%Y-%m-%d")
            )
            exchange = "XHKG" if symbol.upper().endswith((".HK", ".HKG")) else "XNAS"
            out.append({
                "order_book_id": oid,
                "symbol": symbol,
                "type": "CS",
                "listed_date": listed,
                "de_listed_date": "0000-00-00",
                "round_lot": 100,
                "exchange": exchange,
                "board_type": "MainBoard",
                "market_tplus": 1,
                "status": "Active",
                "special_type": "Normal",
                "industry_code": "S90",
                "industry_name": "Yahoo Finance(仅供研究,非 A 股交易规则)",
            })
        return out

    def daily_raw(self, oid: str) -> pd.DataFrame:
        self._load(oid)
        return self._daily[oid].copy()

    def adjust_factor(self, oid: str) -> pd.Series:
        self._load(oid)
        return self._factor[oid].copy()

    def dividends(self, oid: str) -> pd.DataFrame:
        self._load(oid)
        return self._dividends[oid].copy()

    def splits(self, oid: str) -> pd.DataFrame:
        self._load(oid)
        return self._splits[oid].copy()

    def suspended_days(self, oid: str) -> list[int]:
        """Yahoo chart 无停牌标志 → 恒为空(停牌日通常直接没有 bar)。"""
        self._load(oid)
        return []

    def st_days(self, oid: str) -> list[int]:
        """海外市场无 A 股 ST 制度 → 恒为空。"""
        return []

    # ---- 加载与映射 --------------------------------------------------------
    @staticmethod
    def _empty_daily() -> pd.DataFrame:
        return pd.DataFrame(
            {c: pd.Series(dtype=float) for c in DAILY_COLUMNS},
            index=pd.DatetimeIndex([], name="date"),
        )[list(DAILY_COLUMNS)]

    def _load(self, oid: str) -> None:
        if oid in self._loaded:
            return
        if oid not in self._by_oid:
            raise KeyError(f"未知的合约代码 {oid!r},可用:{self.oids}")
        symbol = self._by_oid[oid]
        tz = self._timezones[symbol]
        payload = self.fetch_json(self.chart_url(symbol))
        chart = payload.get("chart") or {}
        if chart.get("error"):
            raise RuntimeError(f"Yahoo {symbol} chart 错误:{chart['error']}")
        results = chart.get("result") or []
        if not results:
            raise RuntimeError(f"Yahoo {symbol} chart 无 result")
        result = results[0]
        timestamps = result.get("timestamp") or []
        index = pd.DatetimeIndex(
            [_epoch_to_local_date(v, tz) for v in timestamps], name="date"
        )
        indicators = result.get("indicators") or {}
        quotes = indicators.get("quote") or [{}]
        quote = quotes[0] if quotes else {}
        daily = self._map_daily(quote, index)
        self._daily[oid] = daily
        adj_blocks = indicators.get("adjclose") or []
        adj_values = adj_blocks[0].get("adjclose") if adj_blocks else None
        events = result.get("events") or {}
        div_dates = {self._event_date(k, v, tz) for k, v in (events.get("dividends") or {}).items()}
        self._factor[oid] = self._map_factor(adj_values, daily, div_dates, tz)
        self._dividends[oid] = self._map_dividends(events.get("dividends") or {}, tz)
        self._splits[oid] = self._map_splits(events.get("splits") or {}, tz)
        self._loaded.add(oid)

    @staticmethod
    def _event_date(key: object, value: object, tz: str) -> pd.Timestamp:
        if isinstance(value, Mapping) and value.get("date") is not None:
            return _epoch_to_local_date(value["date"], tz)
        return _epoch_to_local_date(key, tz)

    def _map_daily(self, quote: Mapping[str, object], index: pd.DatetimeIndex) -> pd.DataFrame:
        if not isinstance(quote, Mapping) or not quote:
            self._warn("chart.indicators.quote 为空,返回空日线")
            return self._empty_daily()
        n = len(index)
        data: dict[str, np.ndarray] = {}
        for col in ("open", "high", "low", "close", "volume"):
            values = list(quote.get(col) or [])
            values += [None] * max(0, n - len(values))
            data[col] = pd.to_numeric(pd.Series(values[:n]), errors="coerce").to_numpy(dtype=float)
        out = pd.DataFrame(data, index=index)
        out = out[~out.index.isna() & ~out["close"].isna()]
        out = out[~out.index.duplicated(keep="last")].sort_index()
        # Yahoo 不返回成交额:以 close * volume 近似(不是交易所真实成交额)
        out["total_turnover"] = out["close"] * out["volume"]
        return out[list(DAILY_COLUMNS)]

    def _map_factor(
        self,
        adj_values: object,
        daily: pd.DataFrame,
        event_dates: set[pd.Timestamp],
        tz: str,
    ) -> pd.Series:
        """factor = adjclose / close;异常跳变只告警不篡改。"""
        ones = pd.Series(1.0, index=daily.index, name="adjust_factor", dtype=float)
        if adj_values is None:
            self._warn("chart 无 adjclose,复权因子置 1.0(不虚构复权)")
            return ones
        values = list(adj_values)
        values += [None] * max(0, len(daily.index) - len(values))
        adj = pd.to_numeric(pd.Series(values[:len(daily.index)]), errors="coerce").to_numpy(dtype=float)
        close = daily["close"].to_numpy(dtype=float)
        with np.errstate(divide="ignore", invalid="ignore"):
            factor = adj / np.where(close > 0, close, np.nan)
        series = pd.Series(factor, index=daily.index, name="adjust_factor", dtype=float)
        if series.isna().any() or (series <= 0).any():
            self._warn("adjclose/close 存在缺失或非正值,异常因子按 1.0 处理")
            series = series.where(series.notna() & (series > 0), 1.0)
        # Yahoo 复权因子随时间非递减(反向看即"非递增");非事件日跳变应 <=1%
        ratio = series / series.shift(1)
        for date, r in zip(series.index, ratio):
            if pd.isna(r):
                continue
            if r < 1.0 - 1e-9:
                self._warn(f"{date.date()}:复权因子随时间下降({r:.6f}),请核对 adjclose")
            elif r > 1.0 + _MAX_FACTOR_JUMP and date.normalize() not in event_dates:
                self._warn(
                    f"{date.date()}:复权因子跳变 {r - 1:.2%} 超过 1% 且当日无分红/拆股事件"
                )
        return series.astype(float)

    @staticmethod
    def _empty_dividends() -> pd.DataFrame:
        return pd.DataFrame(columns=_DIVIDEND_COLUMNS)

    def _map_dividends(self, events: Mapping[str, object], tz: str) -> pd.DataFrame:
        if not events:
            return self._empty_dividends()
        rows = []
        for key, item in events.items():
            if not isinstance(item, Mapping):
                continue
            ex = self._event_date(key, item, tz)
            if pd.isna(ex):
                continue
            amount = pd.to_numeric(pd.Series([item.get("amount")]), errors="coerce").iloc[0]
            if pd.isna(amount):
                continue
            d8 = int(ex.strftime("%Y%m%d"))
            # Yahoo 只有除息日与每股金额;登记/公告/派息日无公开字段,保守回填除息日
            rows.append({
                "book_closure_date": d8,
                "announcement_date": d8,
                "dividend_cash_before_tax": round(float(amount) * 100.0, 6),
                "ex_dividend_date": d8,
                "payable_date": d8,
                "round_lot": 100,
            })
        if not rows:
            return self._empty_dividends()
        return pd.DataFrame(rows)[_DIVIDEND_COLUMNS]

    @staticmethod
    def _empty_splits() -> pd.DataFrame:
        return pd.DataFrame(columns=_SPLIT_COLUMNS)

    def _map_splits(self, events: Mapping[str, object], tz: str) -> pd.DataFrame:
        if not events:
            return self._empty_splits()
        rows = []
        for key, item in events.items():
            if not isinstance(item, Mapping):
                continue
            ex = self._event_date(key, item, tz)
            if pd.isna(ex):
                continue
            numerator = pd.to_numeric(pd.Series([item.get("numerator")]), errors="coerce").iloc[0]
            denominator = pd.to_numeric(pd.Series([item.get("denominator", 1)]), errors="coerce").iloc[0]
            if pd.isna(numerator) or pd.isna(denominator) or denominator == 0:
                continue
            rows.append({
                "ex_date": int(ex.strftime("%Y%m%d")) * 1_000_000,
                "split_factor": float(numerator) / float(denominator),
            })
        if not rows:
            return self._empty_splits()
        return pd.DataFrame(rows)[_SPLIT_COLUMNS].sort_values("ex_date").reset_index(drop=True)

    def _warn(self, message: str) -> None:
        self.warnings.append(message)
