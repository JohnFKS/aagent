"""Tushare Pro HTTP 数据源(A 股主力源,实现 BarSource 协议)。

口径(与 ``docs/data-processing-conventions.md`` ADR-1 完全一致):
- ``daily`` 接口返回**真实价(不复权)**;``vol`` 单位是"手"(1 手 = 100 股),
  ``amount`` 单位是"千元" → 分别 ×100 / ×1000 落到 volume / total_turnover;
- ``adj_factor`` 接口的 ``adj_factor`` 字段**已经是累计后复权(hfq)因子**,
  即 ``hfq_price = raw_price * adj_factor``(与「原始价 × 因子 = 后复权价」一致),
  无需再用 ``pro_bar(adj='hfq')`` 反推;本源只按交易日索引对齐 + 前向填充,
  不改变数值。该语义可用 ``pro_bar(ts_code, adj='hfq')`` 的收盘序列与
  ``daily.close * adj_factor`` 逐日比对来验证(两者应在浮点误差内相等);
- ``dividend.cash_div_tax`` 按 Tushare 文档是**每股税前现金股利**,协议要求
  "每 round_lot(100)股派息" → ×100;
- ``split.split_factor`` 是"每股拆为 N 股",ex_date 从 YYYYMMDD 补 14 位;
- ``suspend_d`` / ``stk_st`` / ``namechange`` 均 best-effort:接口无权限或异常
  时返回空结果并把原因写入 ``self.warnings``,不影响日线主链路;
- ``stock_basic``(以及 ETF 的 ``fund_basic``)best-effort 提供合约元数据,
  拿不到时用保守占位(数据起点当上市日、代码当名称),绝不伪造事件数据。

网络层完全可注入:``client`` 可以是
1. ``request(api_name, params, fields) -> list[dict]`` 可调用对象(推荐离线测试);
2. ``httpx.Client``(或其兼容替身,需有 ``post(url, json=...)``);
注入对象在构造阶段**不会**发起任何请求;未注入时惰性创建 httpx.Client。
Token 优先取 ``token=``,否则读环境变量 ``TUSHARE_TOKEN``;两者都没有且未注入
client 时立即给出清晰错误。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

import pandas as pd

from aquant.data.provider import DAILY_COLUMNS

__all__ = ["TushareSource"]

_API_URL = "https://api.tushare.pro"

# 免费账号 adj_factor 常限流 1 次/分钟;真实 HTTP 路径按此间隔节流,避免因子被置 1.0
_ADJ_FACTOR_MIN_INTERVAL = 61.0
_LAST_ADJ_FACTOR_CALL = -1e9

_DAILY_FIELDS = "trade_date,open,high,low,close,vol,amount"
_FACTOR_FIELDS = "trade_date,adj_factor"
_DIVIDEND_FIELDS = "ts_code,ann_date,record_date,ex_date,pay_date,cash_div_tax,div_proc"
_SPLIT_FIELDS = "ts_code,split_date,split_factor"
_SUSPEND_FIELDS = "ts_code,trade_date,suspend_type"
_STK_ST_FIELDS = "ts_code,trade_date,name,type"
_NAMECHANGE_FIELDS = "ts_code,name,ann_date,change_date"
_STOCK_BASIC_FIELDS = "ts_code,symbol,name,area,industry,list_date,delist_date,list_status"
_FUND_BASIC_FIELDS = "ts_code,symbol,name,list_date,delist_date,list_status"

_DIVIDEND_COLUMNS = [
    "book_closure_date", "announcement_date", "dividend_cash_before_tax",
    "ex_dividend_date", "payable_date", "round_lot",
]
_SPLIT_COLUMNS = ["ex_date", "split_factor"]

_EXCHANGE_SUFFIX = {"XSHG": "SH", "XSHE": "SZ", "BJ": "BJ"}
_SUFFIX_TO_OID = {"SH": "XSHG", "SS": "XSHG", "SZ": "XSHE", "BJ": "BJ"}


def _parse_date(value: Any) -> pd.Timestamp:
    """'YYYYMMDD' / 'YYYY-MM-DD' / 14 位时间戳 → 朴素 Timestamp(失败返回 NaT)。"""
    if value is None:
        return pd.NaT
    if isinstance(value, pd.Timestamp):
        return value.normalize()
    text = str(value).strip()
    if not text or text.lower() in ("nan", "none", "nat", "0000-00-00", "00000000"):
        return pd.NaT
    digits = text[:14] if text[:8].isdigit() else text
    if len(digits) >= 8 and digits[:8].isdigit():
        try:
            return pd.Timestamp(datetime.strptime(digits[:8], "%Y%m%d"))
        except ValueError:
            return pd.NaT
    return pd.to_datetime(text, errors="coerce")


def _date8(value: Any) -> Any:
    ts = _parse_date(value)
    return int(ts.year * 10000 + ts.month * 100 + ts.day) if pd.notna(ts) else None


def _date_str(value: Any) -> str | None:
    ts = _parse_date(value)
    return ts.strftime("%Y-%m-%d") if pd.notna(ts) else None


def _oid_of(code: str) -> str:
    """六位代码 / Tushare ts_code / 平台 oid → 平台 oid。"""
    text = str(code).strip().upper()
    if "." in text:
        symbol, _, suffix = text.partition(".")
        mapped = _SUFFIX_TO_OID.get(suffix.upper())
        if mapped:
            return f"{symbol}.{mapped}"
        text = symbol
    if not (text.isdigit() and len(text) == 6):
        raise ValueError(f"无法识别的 A 股代码 {code!r}(应为六位数字或带 SZ/SH/BJ 后缀)")
    if text.startswith("6"):
        return f"{text}.XSHG"
    if text.startswith(("4", "8", "92")):
        return f"{text}.BJ"
    return f"{text}.XSHE"


def _ts_code_of(oid: str) -> str:
    symbol, _, suffix = oid.partition(".")
    return f"{symbol}.{_EXCHANGE_SUFFIX.get(suffix.upper(), 'SZ')}"


def _board_type_of(symbol: str) -> str:
    if symbol.startswith(("688", "689")):
        return "KSH"
    if symbol.startswith(("300", "301")):
        return "GEM"
    if symbol.startswith(("4", "8", "92")):
        return "BJS"
    return "MainBoard"


class TushareFactorUnavailableError(RuntimeError):
    """复权因子不可用:绝不以 1.0 代替真实因子,否则回测价格口径错误。"""


class TushareSource:
    """Tushare Pro 日线源。

    :param codes: 六位代码 / ts_code / oid 列表,如 ``['000001', '600519.SH']``
    :param start/end: ``'YYYY-MM-DD'``(闭区间)
    :param token: Tushare token;缺省读 ``TUSHARE_TOKEN`` 环境变量
    :param client: 注入的 ``request`` 可调用对象或 httpx.Client(测试可完全离线)
    :param oids: 可选的显式 oid 列表或 ``{输入代码: oid}`` 映射;
                 用于把外部代码体系映射到 RQAlpha 风格 oid
    :param request: ``client`` 的别名,便于按 ``request(api_name, params, fields)`` 注入
    """

    API_URL = _API_URL

    def __init__(
        self,
        codes: Sequence[str],
        start: str,
        end: str,
        *,
        token: str | None = None,
        client: Any | None = None,
        oids: Mapping[str, str] | Sequence[str] | None = None,
        request: Callable[..., Any] | None = None,
    ) -> None:
        inputs = list(codes or [])
        if not inputs:
            raise ValueError("codes 不能为空,如 ['000001', '600519']")
        self.start, self.end = pd.Timestamp(start), pd.Timestamp(end)
        if self.start >= self.end:
            raise ValueError(f"start({start}) 必须早于 end({end})")

        if oids is None:
            normalized = [_oid_of(c) for c in inputs]
        elif isinstance(oids, Mapping):
            normalized = [_oid_of(oids.get(c, c)) for c in inputs]  # type: ignore[arg-type]
        else:
            if len(oids) != len(inputs):
                raise ValueError("oids 长度必须与 codes 一致")
            normalized = [_oid_of(c) for c in oids]
        self.oids = list(dict.fromkeys(normalized))
        self._ts_codes = {oid: _ts_code_of(oid) for oid in self.oids}
        self._by_ts = {ts: oid for oid, ts in self._ts_codes.items()}

        self.token = token if token is not None else os.environ.get("TUSHARE_TOKEN")
        if not self.token and client is None and request is None:
            raise ValueError(
                "Tushare 缺少 token:请传入 token='...' 或设置环境变量 TUSHARE_TOKEN"
            )

        self._request_fn: Callable[..., Any] | None = None
        self._client: Any = None
        self._owns_client = False
        if callable(request):
            self._request_fn = request
        elif callable(client):
            self._request_fn = client
        elif client is not None:
            self._client = client

        self.warnings: list[str] = []
        self._daily: dict[str, pd.DataFrame] = {}
        self._factor: dict[str, pd.Series] = {}
        self._factor_errors: dict[str, str] = {}
        self._dividends: dict[str, pd.DataFrame] = {}
        self._splits: dict[str, pd.DataFrame] = {}
        self._suspended: dict[str, list[int]] = {}
        self._st: dict[str, list[int]] = {}
        self._basics: dict[str, dict] = {}
        self._basics_loaded = False
        self._loaded: set[str] = set()

    # ---- 网络层 ------------------------------------------------------------
    def _http(self) -> Any:
        if self._client is None:
            import httpx  # 已声明为必需依赖,惰性导入以防构造期副作用

            self._client = httpx.Client(timeout=30.0)
            self._owns_client = True
        return self._client

    def request(self, api_name: str, params: dict[str, Any], fields: str) -> list[dict]:
        """调用 Tushare ``api_name``,返回 ``list[dict]`` 行。

        这是唯一的出网点,测试可直接替换/注入;失败由 :meth:`_call` 降级为空。
        """
        if self._request_fn is not None:
            raw = self._request_fn(api_name, dict(params), fields)
        else:
            # 默认路径在构造期已强制检查 token;注入的 client 由调用方自行负责凭据
            payload = {
                "api_name": api_name,
                "token": self.token,
                "params": dict(params),
                "fields": fields,
            }
            response = self._http().post(self.API_URL, json=payload)
            if hasattr(response, "raise_for_status"):
                response.raise_for_status()
            raw = response.json() if hasattr(response, "json") else response
        rows = self._as_rows(raw, api_name)
        return [dict(row) for row in rows]

    @staticmethod
    def _as_rows(raw: Any, api_name: str) -> list[dict]:
        """兼容三种返回形态:行列表、装饰代理的 ``.json()``、原始 Tushare 响应 dict。"""
        if hasattr(raw, "json") and not isinstance(raw, (dict, list)):
            raw = raw.json()
        if isinstance(raw, list):
            return [row for row in raw if isinstance(row, dict)]
        if not isinstance(raw, dict):
            raise RuntimeError(f"Tushare {api_name} 返回格式无法识别:{type(raw)!r}")
        code = raw.get("code", 0)
        if str(code) not in ("0", "None"):
            raise RuntimeError(f"Tushare {api_name} 返回错误 code={code}:{raw.get('msg')}")
        data = raw.get("data") or {}
        if not isinstance(data, Mapping):
            return []
        names = list(data.get("fields") or [])
        return [
            dict(zip(names, item))
            for item in (data.get("items") or [])
            if isinstance(item, (list, tuple))
        ]

    def _warn(self, message: str) -> None:
        self.warnings.append(message)

    def _call(self, api_name: str, params: dict[str, Any], fields: str) -> list[dict]:
        """best-effort 调用:非关键接口不可用 → 空表 + warning;因子不可用则抛错。

        免费账号 ``adj_factor`` 常限流 1 次/分钟:这里对真实 HTTP 路径做节流与一次重试,
        避免把"拿不到因子"误当成"因子等于 1"。注入的测试 client 不做等待。
        """
        import time

        global _LAST_ADJ_FACTOR_CALL

        real_http = self._request_fn is None
        if real_http and api_name == "adj_factor":
            wait = _ADJ_FACTOR_MIN_INTERVAL - (time.monotonic() - _LAST_ADJ_FACTOR_CALL)
            if wait > 0:
                time.sleep(wait)
            _LAST_ADJ_FACTOR_CALL = time.monotonic()
        try:
            rows = self.request(api_name, params, fields)
        except Exception as exc:  # 权限/字段变更降级为空;因子失败由 _map_factor 拒绝
            if (
                real_http and api_name == "adj_factor" and "40203" in str(exc)
            ):
                time.sleep(_ADJ_FACTOR_MIN_INTERVAL)
                _LAST_ADJ_FACTOR_CALL = time.monotonic()
                rows = self.request(api_name, params, fields)
            else:
                self._warn(f"{api_name} 不可用({exc!r}),返回空结果")
                return []
        if not isinstance(rows, list):
            self._warn(f"{api_name} 返回非列表 {type(rows)!r},返回空结果")
            return []
        return rows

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
        self._load_basics()
        out: list[dict] = []
        for oid in self.oids:
            symbol = oid.partition(".")[0]
            info = self._basics.get(oid, {})
            listed = _date_str(info.get("list_date")) or self.start.strftime("%Y-%m-%d")
            delisted_date = _date_str(info.get("delist_date"))
            status = str(info.get("list_status", "L") or "L")
            delisted = bool(delisted_date) or status == "D"
            is_etf = bool(info.get("_is_etf")) or symbol.startswith(("5", "1", "56"))
            item = {
                "order_book_id": oid,
                "symbol": str(info.get("name") or info.get("symbol") or symbol),
                "type": "ETF" if is_etf else "CS",
                "listed_date": listed,
                "de_listed_date": delisted_date or "0000-00-00",
                "round_lot": 100,
                "exchange": oid.partition(".")[2],
                "board_type": _board_type_of(symbol),
                "market_tplus": 1,
                "status": "Delisted" if delisted else "Active",
                "special_type": "ST" if self.st_days(oid) else "Normal",
                "industry_code": "S90",
                "industry_name": str(info.get("industry") or "Tushare(仅供研究)"),
            }
            if is_etf:
                item["fund_type"] = "ETF"
            out.append(item)
        return out

    def daily_raw(self, oid: str) -> pd.DataFrame:
        self._load(oid)
        return self._daily[oid].copy()

    def adjust_factor(self, oid: str) -> pd.Series:
        self._load(oid)
        if oid in self._factor_errors:
            raise TushareFactorUnavailableError(self._factor_errors[oid])
        return self._factor[oid].copy()

    def dividends(self, oid: str) -> pd.DataFrame:
        self._load(oid)
        return self._dividends[oid].copy()

    def splits(self, oid: str) -> pd.DataFrame:
        self._load(oid)
        return self._splits[oid].copy()

    def suspended_days(self, oid: str) -> list[int]:
        self._load(oid)
        return list(self._suspended[oid])

    def st_days(self, oid: str) -> list[int]:
        self._load(oid)
        return list(self._st[oid])

    # ---- 加载与映射 --------------------------------------------------------
    def _load(self, oid: str) -> None:
        if oid in self._loaded:
            return
        if oid not in self.oids:
            raise KeyError(f"未知的合约代码 {oid!r},可用:{self.oids}")
        ts = self._ts_codes[oid]
        s, e = self.start.strftime("%Y%m%d"), self.end.strftime("%Y%m%d")
        range_params = {"ts_code": ts, "start_date": s, "end_date": e}
        daily = self._map_daily(self._call("daily", range_params, _DAILY_FIELDS))
        self._daily[oid] = daily
        try:
            self._factor[oid] = self._map_factor(
                self._call("adj_factor", range_params, _FACTOR_FIELDS), daily.index
            )
        except TushareFactorUnavailableError as exc:
            # 日线本身仍可用(供比价/诊断);真正需要因子的 adjust_factor() 会重抛,
            # 构建器在该处硬失败,绝不会用因子 1.0 生成可回测 bundle。
            self._factor_errors[oid] = str(exc)
            self._factor[oid] = pd.Series(dtype=float)
        self._dividends[oid] = self._map_dividends(
            self._call("dividend", {"ts_code": ts}, _DIVIDEND_FIELDS)
        )
        self._splits[oid] = self._map_splits(
            self._call("split", {"ts_code": ts}, _SPLIT_FIELDS)
        )
        self._suspended[oid] = self._map_suspended(
            self._call("suspend_d", range_params, _SUSPEND_FIELDS)
        )
        self._st[oid] = self._load_st(oid, ts)
        self._loaded.add(oid)

    def _load_basics(self) -> None:
        if self._basics_loaded:
            return
        for api, fields, is_etf in (
            ("stock_basic", _STOCK_BASIC_FIELDS, False),
            ("fund_basic", _FUND_BASIC_FIELDS, True),
        ):
            params = {"list_status": "L"} if api == "stock_basic" else {}
            for row in self._call(api, params, fields):
                oid = self._by_ts.get(str(row.get("ts_code", "")))
                if oid is None:
                    continue
                info = dict(row)
                if is_etf:
                    info["_is_etf"] = True
                if self._basics.get(oid) and is_etf:
                    self._basics[oid].update(info)
                else:
                    self._basics.setdefault(oid, info)
        self._basics_loaded = True

    @staticmethod
    def _empty_daily() -> pd.DataFrame:
        return pd.DataFrame(
            {c: pd.Series(dtype=float) for c in DAILY_COLUMNS},
            index=pd.DatetimeIndex([], name="date"),
        )[list(DAILY_COLUMNS)]

    def _map_daily(self, rows: list[dict]) -> pd.DataFrame:
        """daily → DAILY_COLUMNS:成交量 手→股(×100),成交额 千元→元(×1000)。"""
        if not rows:
            self._warn("daily 无数据,返回空日线")
            return self._empty_daily()
        df = pd.DataFrame(rows)
        missing = [c for c in ("trade_date", "open", "high", "low", "close", "vol", "amount") if c not in df]
        if missing:
            self._warn(f"daily 缺少列 {missing},返回空日线")
            return self._empty_daily()
        index = pd.DatetimeIndex(df["trade_date"].map(_parse_date), name="date")
        out = pd.DataFrame(index=index)
        for target, source in (
            ("open", "open"), ("high", "high"), ("low", "low"), ("close", "close"),
        ):
            out[target] = pd.to_numeric(df[source], errors="coerce").to_numpy(dtype=float)
        # Tushare vol 单位=手(100 股);amount 单位=千元(1000 元)
        out["volume"] = pd.to_numeric(df["vol"], errors="coerce").to_numpy(dtype=float) * 100.0
        out["total_turnover"] = pd.to_numeric(df["amount"], errors="coerce").to_numpy(dtype=float) * 1000.0
        out = out[~out.index.isna() & ~out["close"].isna()]
        out = out[~out.index.duplicated(keep="last")].sort_index()[list(DAILY_COLUMNS)]
        return out

    def _map_factor(self, rows: list[dict], index: pd.DatetimeIndex) -> pd.Series:
        """adj_factor 已是累计 hfq 因子;只对齐日期,不改数值。

        因子拿不到时必须失败:把因子置 1.0 会让除权除息日的真实价直接被当成复权价,
        回测收益与实盘完全不是一回事(这正是平台"缺数据硬失败"要拦的情况)。
        """
        if not rows:
            raise TushareFactorUnavailableError(
                "Tushare adj_factor 无数据或接口不可用(常见:限流 1次/分钟、积分不足)。"
                "拒绝以因子 1.0 继续构建回测数据;请提升接口权限或改用 Baostock 因子。"
            )
        df = pd.DataFrame(rows)
        if not {"trade_date", "adj_factor"} <= set(df):
            raise TushareFactorUnavailableError(
                f"Tushare adj_factor 返回列不完整:{list(df)},拒绝构造复权因子。"
            )
        values = pd.to_numeric(df["adj_factor"], errors="coerce")
        series = pd.Series(values.to_numpy(), index=pd.DatetimeIndex(df["trade_date"].map(_parse_date)))
        series = series[~series.index.isna()].astype(float).sort_index()
        series = series[series > 0]
        aligned = series.reindex(index).ffill().fillna(1.0)
        aligned.name = "adjust_factor"
        return aligned.astype(float)

    @staticmethod
    def _empty_dividends() -> pd.DataFrame:
        return pd.DataFrame(columns=_DIVIDEND_COLUMNS)

    def _map_dividends(self, rows: list[dict]) -> pd.DataFrame:
        """dividend → 协议列;cash_div_tax(每股,税前) ×100 = 每 100 股派息。"""
        if not rows:
            return self._empty_dividends()
        df = pd.DataFrame(rows)
        if "ex_date" not in df or "cash_div_tax" not in df:
            self._warn(f"dividend 缺少关键列(ex_date/cash_div_tax),实际:{list(df)}")
            return self._empty_dividends()
        ex = df["ex_date"].map(_date8)
        cash = pd.to_numeric(df["cash_div_tax"], errors="coerce") * 100.0
        out = pd.DataFrame({
            "book_closure_date": df.get("record_date", df["ex_date"]).map(_date8),
            "announcement_date": df.get("ann_date", df["ex_date"]).map(_date8),
            "dividend_cash_before_tax": cash,
            "ex_dividend_date": ex,
            "payable_date": df.get("pay_date", df["ex_date"]).map(_date8),
            "round_lot": 100,
        })
        out = out.dropna(subset=["ex_dividend_date", "dividend_cash_before_tax"])
        for col in ("book_closure_date", "announcement_date", "payable_date"):
            out[col] = out[col].fillna(out["ex_dividend_date"])
        if out.empty:
            return self._empty_dividends()
        for col in ("book_closure_date", "announcement_date", "ex_dividend_date", "payable_date"):
            out[col] = out[col].astype("int64")
        return out[_DIVIDEND_COLUMNS].reset_index(drop=True)

    @staticmethod
    def _empty_splits() -> pd.DataFrame:
        return pd.DataFrame(columns=_SPLIT_COLUMNS)

    def _map_splits(self, rows: list[dict]) -> pd.DataFrame:
        if not rows:
            return self._empty_splits()
        df = pd.DataFrame(rows)
        date_col = "split_date" if "split_date" in df else ("ex_date" if "ex_date" in df else None)
        if date_col is None or "split_factor" not in df:
            self._warn(f"split 缺少关键列,实际:{list(df)}")
            return self._empty_splits()
        factor = pd.to_numeric(df["split_factor"], errors="coerce")
        ex8 = df[date_col].map(_date8)
        out = pd.DataFrame({
            "ex_date": ex8.map(lambda v: v * 1_000_000 if pd.notna(v) else 0).astype("int64"),
            "split_factor": factor,
        }).dropna(subset=["split_factor"])
        if out.empty:
            return self._empty_splits()
        return out[_SPLIT_COLUMNS].reset_index(drop=True)

    def _map_suspended(self, rows: list[dict]) -> list[int]:
        if not rows:
            return []
        df = pd.DataFrame(rows)
        if "trade_date" not in df:
            self._warn(f"suspend_d 缺少 trade_date 列,实际:{list(df)}")
            return []
        dates = df["trade_date"].map(_parse_date)
        lo, hi = int(self.start.strftime("%Y%m%d")), int(self.end.strftime("%Y%m%d"))
        out = sorted({
            int(d.strftime("%Y%m%d")) for d in dates
            if pd.notna(d) and lo <= int(d.strftime("%Y%m%d")) <= hi
        })
        return out

    def _load_st(self, oid: str, ts: str) -> list[int]:
        """stk_st 优先;无权限时用 namechange 中含 ST 的区间近似(均 best-effort)。"""
        rows = self._call("stk_st", {"ts_code": ts}, _STK_ST_FIELDS)
        if rows and "trade_date" in pd.DataFrame(rows):
            dates = pd.DataFrame(rows)["trade_date"].map(_date8).dropna()
            result = sorted({int(v) for v in dates})
            if result:
                return result
        rows = self._call("namechange", {"ts_code": ts}, _NAMECHANGE_FIELDS)
        if not rows:
            return []
        df = pd.DataFrame(rows)
        if not {"name", "change_date"} <= set(df):
            return []
        df = df.assign(_d=df["change_date"].map(_parse_date)).dropna(subset=["_d"]).sort_values("_d")
        bars = self._daily[oid].index
        result: set[int] = set()
        changes = list(df[["name", "_d"]].itertuples(index=False))
        for i, (name, date) in enumerate(changes):
            if "ST" not in str(name).upper():
                continue
            end = changes[i + 1][1] if i + 1 < len(changes) else None
            for bar in bars:
                if bar >= date and (end is None or bar < end):
                    result.add(int(bar.strftime("%Y%m%d")))
        if not result:
            self._warn(f"{oid}:stk_st/namechange 均未提供 ST 日期,st_days 返回空")
        return sorted(result)
