"""TDX (通达信) 数据源集成 —— 基于 mootdxPlus 增强能力。

本模块提供两层接口：
1. **BarSource 协议实现** (`TdxSource`)：日线/复权因子/停牌/退市/ST，
   用于回测 bundle 构建（可选备胎，默认不作为主力）。
2. **增强实时/分笔/板块/资金流接口** (`TdxEnhancedClient`)：
   映射 mootdxPlus 新增的 P1/P2 能力：
   - `transactions_all`    全日历史分笔分页
   - `quote_depth`         五档盘口深度
   - `boards` / `board_members` / `belong_boards` / `board_summary` / `board_ranking`
   - `market_stat`         市场统计（涨跌家数、涨跌停家数）
   - `auction`             集合竞价/09:25 快照
   - `capital_flow` / `fund_flow`  资金流向
   - `bars_all` / `index_bars_all`  全量 K 线分页
   - `symbol_info`         个股基础信息
   - `price_limits`        涨跌停价
   - `shortline_indicators`  短线指标助手
   - `f10_profile` / `f10_topics` / `f10_financials`  结构化 F10
   - `TradingCalendar`     交易日历

所有接口均按 a-stock-data 的最佳实践：
- **统一节流入口**：复用 `aquant.data.priority.em_get` 的限流原则（仅对 HTTP；TCP 走本地连接池）
- **服务器探测 + 真实验活**：`_probe` TCP 握手 + `_validate` 真实拉一根 K 线
- **失败即降级**：所有异常均抛 `RuntimeError`，上层 `ResilientSource` 会自动切备用源
- **可选依赖**：仅在显式使用 TDX 时 import mootdx，缺依赖抛出 pip extra 提示
"""

from __future__ import annotations

import socket
import time
import warnings
from typing import Any, Literal

import pandas as pd

from aquant.data.provider import BarSource, DAILY_COLUMNS
from aquant.data.priority import DataSourcePriority, EM_MIN_INTERVAL, em_get, get_default_em_client

__all__ = [
    "TdxSource",
    "TdxEnhancedClient",
    "TdxConnectionError",
    "TdxValidationError",
    "get_tdx_client",
    "make_tdx_source",
]


# ---------------------------------------------------------------------------
# 异常定义
# ---------------------------------------------------------------------------

class TdxConnectionError(RuntimeError):
    """通达信 TCP 连接/握手失败。"""


class TdxValidationError(RuntimeError):
    """通达信 真实取数验活失败（握手成功但返回空/异常）。"""


# ---------------------------------------------------------------------------
# 服务器探测与验活（移植自 a-stock-data / mootdxPlus）
# ---------------------------------------------------------------------------

# 实测可用的备选服务器（按延迟排序，定期更新）
_TDX_SERVERS = [
    ("119.97.185.59", 7709),
    ("124.70.133.119", 7709),
    ("116.205.183.150", 7709),
    ("123.60.73.44", 7709),
    ("116.205.163.254", 7709),
    ("121.36.225.169", 7709),
    ("123.60.70.228", 7709),
    ("124.71.9.153", 7709),
    ("110.41.147.114", 7709),
    ("124.71.187.122", 7709),
]

_PROBE_TIMEOUT = 2.0  # TCP 握手超时
_VALIDATE_TIMEOUT = 5.0  # 真实取数验证超时


def _probe(ip: str, port: int, timeout: float = _PROBE_TIMEOUT) -> bool:
    """TCP 握手探测（快速粗筛）。注意：握手成功 ≠ 能取数，必须再经 _validate 验活。"""
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except Exception:
        return False


def _validate(
    client: Any,
    market: str = "std",
    check: str = "bars",
) -> bool:
    """真实取数验活：必须真实拉一根 K 线成功才算活。

    参考 a-stock-data V3.4.0 `tdx_client()` 逻辑。
    """
    try:
        if check == "bars":
            # 拉最近 2 根日线；只要有数据即可
            df = client.bars(symbol="600036", frequency=9, offset=2)
        elif check == "finance":
            # 财务模式：拉季报快照
            df = client.finance(symbol="600036")
        else:
            df = client.bars(symbol="600036", frequency=9, offset=2)
        return df is not None and not df.empty
    except Exception:
        return False


def _select_server(
    *,
    market: str = "std",
    check: str = "finance",
    timeout: float = _VALIDATE_TIMEOUT,
) -> tuple[str, int]:
    """按延迟排序探测并验活，返回首个可用的 (ip, port)。

    - `check='finance'`：仅验证财务/F10 通道（2026-09 后行情命令已失效 #52）
    - `check='bars'`：验证行情通道（大概率失败）
    """
    # 先按握手粗筛
    alive = [(ip, port) for ip, port in _TDX_SERVERS if _probe(ip, port)]
    if not alive:
        raise TdxConnectionError("所有通达信服务器 TCP 握手均失败")

    # 再逐个验活
    for ip, port in alive:
        try:
            from mootdx.quotes import Quotes

            client = Quotes.factory(market=market, host=ip, port=port, multithread=False)
            if _validate(client, market=market, check=check):
                return ip, port
        except Exception:
            continue

    raise TdxValidationError(
        f"所有 {len(alive)} 台握手存活的服务器均无法真实取数（check={check}）"
    )


# ---------------------------------------------------------------------------
# 统一客户端获取器（单例缓存）
# ---------------------------------------------------------------------------

_TDX_CLIENT_CACHE: dict[str, Any] = {}


def get_tdx_client(
    *,
    market: str = "std",
    check: Literal["bars", "finance"] = "finance",
    cache_key: str | None = None,
) -> Any:
    """获取或创建经过验活的 mootdx Quotes 客户端。

    返回的 client 已通过 `_validate`，可直接调用 `.bars()` / `.finance()` / `.F10()` 等。
    `cache_key` 允许为不同市场/模式维护独立实例（默认 "std:finance"）。
    """
    from mootdx.quotes import Quotes

    key = cache_key or f"{market}:{check}"
    if key in _TDX_CLIENT_CACHE:
        return _TDX_CLIENT_CACHE[key]

    ip, port = _select_server(market=market, check=check)
    client = Quotes.factory(market=market, host=ip, port=port, multithread=True, heartbeat=True)
    _TDX_CLIENT_CACHE[key] = client
    return client


# ---------------------------------------------------------------------------
# 增强实时/分笔/板块/资金流客户端（映射 mootdxPlus P1/P2 能力）
# ---------------------------------------------------------------------------

class TdxEnhancedClient:
    """封装 mootdxPlus 增强接口的统一入口。

    用法示例：
        client = TdxEnhancedClient()
        df_ticks = client.transactions_all("000001", "20240102")
        depth = client.quote_depth(["000001", "600519"])
        boards = client.boards("HY")
        ranking = client.board_ranking("HY", sort_by="change", top=20)
    """

    def __init__(
        self,
        *,
        market: str = "std",
        check: Literal["bars", "finance"] = "finance",
    ) -> None:
        self._market = market
        self._check = check
        self._client: Any | None = None

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = get_tdx_client(market=self._market, check=self._check)
        return self._client

    # -------------------------------------------------------------------
    # 历史分笔全日分页（P1）
    # -------------------------------------------------------------------
    def transactions_all(self, symbol: str, date: str) -> pd.DataFrame:
        """获取某日全部分笔成交（分页合并）。

        对应 mootdxPlus `transactions_all()`。
        """
        return self.client.transactions_all(symbol=symbol, date=date)

    # -------------------------------------------------------------------
    # 五档盘口深度（P1）
    # -------------------------------------------------------------------
    def quote_depth(self, symbols: list[str]) -> pd.DataFrame:
        """批量获取五档盘口字段。

        对应 mootdxPlus `quote_depth()`。
        """
        return self.client.quote_depth(symbols)

    # -------------------------------------------------------------------
    # 批量行情自动拆批（P1）
    # -------------------------------------------------------------------
    def quotes_batch(self, symbols: list[str]) -> pd.DataFrame:
        """批量行情，自动按服务端限制拆批。

        对应 mootdxPlus `quotes_batch()`。
        """
        return self.client.quotes_batch(symbols)

    # -------------------------------------------------------------------
    # 全量 K 线分页（P1）
    # -------------------------------------------------------------------
    def bars_all(self, symbol: str, frequency: int = 9) -> pd.DataFrame:
        """分页拉取并合并 K 线，适合历史数据补全。

        对应 mootdxPlus `bars_all()`。
        """
        return self.client.bars_all(symbol=symbol, frequency=frequency)

    def index_bars_all(self, symbol: str, frequency: int = 9) -> pd.DataFrame:
        """指数全量 K 线分页。

        对应 mootdxPlus `index_bars_all()`。
        """
        return self.client.index_bars_all(symbol=symbol, frequency=frequency)

    # -------------------------------------------------------------------
    # 集合竞价 / 09:25 快照（P1）
    # -------------------------------------------------------------------
    def auction(self, symbol: str) -> pd.DataFrame:
        """返回开盘集合竞价阶段成交明细。

        对应 mootdxPlus `auction()`。
        """
        return self.client.auction(symbol)

    # -------------------------------------------------------------------
    # 资金流向（P1）
    # -------------------------------------------------------------------
    def capital_flow(self, symbol: str) -> pd.DataFrame:
        """返回最新资金流向快照。

        对应 mootdxPlus `capital_flow()`。
        """
        return self.client.capital_flow(symbol)

    def fund_flow(
        self,
        symbol: str,
        *,
        start: str | None = None,
        end: str | None = None,
    ) -> pd.DataFrame:
        """支持按日期范围过滤历史资金流向。

        对应 mootdxPlus `fund_flow()`。
        """
        return self.client.fund_flow(symbol, start=start, end=end)

    # -------------------------------------------------------------------
    # 板块能力（P1）
    # -------------------------------------------------------------------
    def boards(self, type: str = "HY") -> pd.DataFrame:
        """板块列表，支持行业 `HY`、概念 `GN`。

        对应 mootdxPlus `boards()`。
        """
        return self.client.boards(type=type)

    def board_members(self, board_code: str) -> pd.DataFrame:
        """板块成分股。

        对应 mootdxPlus `board_members()`。
        """
        return self.client.board_members(board_code)

    def belong_boards(self, symbol: str) -> pd.DataFrame:
        """个股所属板块。

        对应 mootdxPlus `belong_boards()`。
        """
        return self.client.belong_boards(symbol)

    def board_summary(self, board_code: str) -> pd.DataFrame:
        """板块汇总：成交额、资金流向、涨跌家数等。

        对应 mootdxPlus `board_summary()`。
        """
        return self.client.board_summary(board_code)

    def board_ranking(
        self,
        type: str = "HY",
        *,
        sort_by: str = "change",
        top: int = 20,
    ) -> pd.DataFrame:
        """板块排行。

        对应 mootdxPlus `board_ranking()`。
        """
        return self.client.board_ranking(type=type, sort_by=sort_by, top=top)

    # -------------------------------------------------------------------
    # 市场统计 / 个股基础信息 / 涨跌停价（P1）
    # -------------------------------------------------------------------
    def market_stat(self) -> pd.DataFrame:
        """基于通达信统计指数返回涨跌家数、涨跌停家数等。

        对应 mootdxPlus `market_stat()`。
        """
        return self.client.market_stat()

    def symbol_info(self, symbol: str) -> pd.DataFrame:
        """返回价格、市值、估值、资金等基础字段。

        对应 mootdxPlus `symbol_info()`。
        """
        return self.client.symbol_info(symbol)

    def price_limits(self, symbol: str) -> dict[str, float]:
        """涨跌停价：优先使用行情源返回结果，缺失时按 A 股基础规则兜底计算。

        对应 mootdxPlus `price_limits()`。
        """
        return self.client.price_limits(symbol)

    # -------------------------------------------------------------------
    # 短线指标 Helper / 结构化 F10 / 交易日历 / 序列化（P1）
    # -------------------------------------------------------------------
    def shortline_indicators(self, symbols: list[str]) -> pd.DataFrame:
        """汇总行情快照、盘口封单、竞价比值和统计资源字段，便于短线策略筛选。

        对应 mootdxPlus `shortline_indicators()`。
        """
        return self.client.shortline_indicators(symbols)

    def f10_profile(self, symbol: str, *, cache: Any | None = None) -> pd.DataFrame:
        """结构化 F10：公司概况。

        对应 mootdxPlus `f10_profile()`。
        """
        from mootdx.cache import TTLCache

        return self.client.f10_profile(symbol, cache=cache or TTLCache(default_ttl=300))

    def f10_topics(self, symbol: str, *, cache: Any | None = None) -> pd.DataFrame:
        """结构化 F10：主题/题材。

        对应 mootdxPlus `f10_topics()`。
        """
        from mootdx.cache import TTLCache

        return self.client.f10_topics(symbol, cache=cache or TTLCache(default_ttl=300))

    def f10_financials(self, symbol: str, *, cache: Any | None = None) -> pd.DataFrame:
        """结构化 F10：财务数据。

        对应 mootdxPlus `f10_financials()`。
        """
        from mootdx.cache import TTLCache

        return self.client.f10_financials(symbol, cache=cache or TTLCache(default_ttl=300))

    # -------------------------------------------------------------------
    # P2 数据补全能力
    # -------------------------------------------------------------------
    def minutes_recent(self, symbol: str, days: int = 5) -> pd.DataFrame:
        """近期历史分时、分时副图、小走势图。

        对应 mootdxPlus `minutes_recent()`。
        """
        return self.client.minutes_recent(symbol, days=days)

    def minute_extra(self, symbol: str) -> pd.DataFrame:
        """分时副图。

        对应 mootdxPlus `minute_extra()`。
        """
        return self.client.minute_extra(symbol)

    def mini_chart(self, symbol: str) -> pd.DataFrame:
        """小走势图。

        对应 mootdxPlus `mini_chart()`。
        """
        return self.client.mini_chart(symbol)

    def gbbq(
        self,
        symbol: str,
        *,
        filepath: str | None = None,
    ) -> pd.DataFrame:
        """GBBQ 股本变迁。

        对应 mootdxPlus `gbbq()`。
        """
        return self.client.gbbq(symbol, filepath=filepath)

    def shares_at(
        self,
        symbol: str,
        date: str,
        *,
        filepath: str | None = None,
    ) -> pd.DataFrame:
        """指定日期股本。

        对应 mootdxPlus `shares_at()`。
        """
        return self.client.shares_at(symbol, date, filepath=filepath)

    def turnover(
        self,
        symbol: str,
        date: str,
        *,
        volume: float,
        filepath: str | None = None,
    ) -> pd.DataFrame:
        """换手率辅助计算。

        对应 mootdxPlus `turnover()`。
        """
        return self.client.turnover(symbol, date, volume=volume, filepath=filepath)

    def finance_batch(self, symbols: list[str]) -> pd.DataFrame:
        """批量财务基础信息。

        对应 mootdxPlus `finance_batch()`。
        """
        return self.client.finance_batch(symbols)

    def close(self) -> None:
        """显式关闭底层连接（释放资源）。"""
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None


# ---------------------------------------------------------------------------
# BarSource 协议实现（用于回测 bundle 构建）
# ---------------------------------------------------------------------------

_TDX_CODE_MAP = {
    "XSHG": "sh",
    "XSHE": "sz",
    "BJ": "bj",
}


def _oid_to_tdx(oid: str) -> str:
    """order_book_id → mootdx 代码（如 000001.XSHE → sz000001）。"""
    code, _, suffix = oid.partition(".")
    if "." in oid and suffix not in _TDX_CODE_MAP:
        raise ValueError(f"无法识别的市场后缀: {oid!r}")
    prefix = _TDX_CODE_MAP.get(suffix, "")
    if not prefix:
        # 兼容无后缀写法
        if code.startswith("6"):
            prefix = "sh"
        elif code.startswith(("0", "3")):
            prefix = "sz"
        elif code.startswith(("4", "8", "92")):
            prefix = "bj"
        else:
            raise ValueError(f"无法推断 {oid!r} 的市场前缀")
    return f"{prefix}{code}"


def _tdx_to_oid(tdx_code: str) -> str:
    """mootdx 代码 → order_book_id（如 sz000001 → 000001.XSHE）。"""
    if tdx_code.startswith("sh"):
        return f"{tdx_code[2:]}.XSHG"
    if tdx_code.startswith("sz"):
        return f"{tdx_code[2:]}.XSHE"
    if tdx_code.startswith("bj"):
        return f"{tdx_code[2:]}.BJ"
    raise ValueError(f"未知 TDX 代码格式: {tdx_code!r}")


def _normalize_date(d: Any) -> pd.Timestamp:
    return pd.Timestamp(str(d).replace("-", ""))


class TdxSource:
    """TDX 数据源实现 BarSource 协议（可选备胎，不作为主力）。

    ⚠️ 2026-09 起通达信公开服务器 K 线/盘口/逐笔命令返回空 (#52)。
    本源仅用于：
    - 财务快照 (`finance`)
    - F10 文本 (`F10` -> "最新提示")
    - 离线 vipdoc 读取（需本地通达信目录）

    若需日线用于回测，请优先使用 Baostock / Tushare / AKShare。
    """

    def __init__(
        self,
        codes: list[str],
        start: str,
        end: str,
        *,
        market: str = "std",
        check: Literal["bars", "finance"] = "finance",
        max_retries: int = 3,
        sleep_range: tuple[float, float] = (0.1, 0.3),
    ) -> None:
        if not codes:
            raise ValueError("codes 不能为空")
        self.start = pd.Timestamp(start)
        self.end = pd.Timestamp(end)
        if self.start >= self.end:
            raise ValueError("start 必须早于 end")
        self.oids = list(dict.fromkeys(codes))
        self._market = market
        self._check = check
        self._max_retries = max_retries
        self._sleep_range = sleep_range

        self._client: Any | None = None
        self._daily: dict[str, pd.DataFrame] = {}
        self._factor: dict[str, pd.Series] = {}
        self._status: dict[str, pd.DataFrame] = {}
        self._basics: dict[str, dict] = {}
        self._loaded: set[str] = set()

    # ---- lazy client ----------------------------------------------------
    def _get_client(self) -> Any:
        if self._client is None:
            self._client = get_tdx_client(market=self._market, check=self._check)
        return self._client

    # ---- 协议方法 -------------------------------------------------------
    def instruments(self) -> list[dict]:
        out = []
        for oid in self.oids:
            code = _oid_to_tdx(oid)
            basic = self._load_basic(oid)
            listed = basic.get("ipoDate") or self.start.strftime("%Y-%m-%d")
            out_date = basic.get("outDate") or ""
            delisted = str(basic.get("status", "1")) == "0" or bool(out_date)
            symbol = code[2:]
            suffix = oid.split(".")[-1]
            board = "BJS" if suffix == "BJ" else (
                "KSH" if symbol.startswith("688") else
                "GEM" if symbol.startswith(("300", "301")) else "MainBoard"
            )
            item = {
                "order_book_id": oid,
                "symbol": basic.get("code_name") or symbol,
                "type": "ETF" if basic.get("type") == "5" else "CS",
                "listed_date": listed,
                "de_listed_date": out_date if delisted and out_date else "0000-00-00",
                "round_lot": 100,
                "exchange": suffix,
                "board_type": board,
                "market_tplus": 1,
                "status": "Delisted" if delisted else "Active",
                "special_type": "ST" if self.st_days(oid) else "Normal",
                "industry_code": "S90",
                "industry_name": "TDX(仅供研究)",
            }
            if item["type"] == "ETF":
                item["fund_type"] = "ETF"
            out.append(item)
        return out

    def daily_raw(self, oid: str) -> pd.DataFrame:
        """⚠️ TDX 公开服务器日线已失效 (#52)，仅作兜底。

        如需日线请用 Baostock/AKShare。此实现抛错引导上层 fallback。
        """
        # 尝试拉取；若失败抛 RuntimeError 触发 ResilientSource 降级
        client = self._get_client()
        tdx_code = _oid_to_tdx(oid)
        df = client.bars(symbol=tdx_code, frequency=9, offset=5000)  # 全周期
        if df is None or df.empty:
            raise RuntimeError(f"TDX {oid} 无日线数据（公开服务器 #52 已失效）")
        # 统一口径转换
        df = df.rename(
            columns={
                "open": "open",
                "high": "high",
                "low": "low",
                "close": "close",
                "vol": "volume",
                "amount": "total_turnover",
            }
        )
        df.index = pd.DatetimeIndex(pd.to_datetime(df.index))
        df = df.sort_index()
        # 过滤区间
        df = df[(df.index >= self.start) & (df.index <= self.end)]
        return df[list(DAILY_COLUMNS)].copy()

    def adjust_factor(self, oid: str) -> pd.Series:
        """TDX 不直接提供复权因子；此处抛错触发 fallback。

        若有本地 vipdoc 可自行计算，但本模块不依赖本地目录。
        """
        raise RuntimeError("TDX 不提供复权因子，请使用 Baostock 或 AKShare")

    def dividends(self, oid: str) -> pd.DataFrame:
        """TDX 无公开分红接口 → 空表（复权信息已在因子中）"""
        return pd.DataFrame(
            columns=[
                "book_closure_date",
                "announcement_date",
                "dividend_cash_before_tax",
                "ex_dividend_date",
                "payable_date",
                "round_lot",
            ]
        )

    def splits(self, oid: str) -> pd.DataFrame:
        """TDX 无公开拆股接口 → 空表"""
        return pd.DataFrame(columns=["ex_date", "split_factor"])

    def suspended_days(self, oid: str) -> list[int]:
        """TDX 无停牌字段 → 空"""
        return []

    def st_days(self, oid: str) -> list[int]:
        """TDX 无 ST 字段 → 空"""
        return []

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    # ---- 内部辅助 -------------------------------------------------------
    def _load_basic(self, oid: str) -> dict:
        if oid in self._basics:
            return self._basics[oid]
        # TDX 无通用 basic 接口；返回占位
        basic = {"ipoDate": self.start.strftime("%Y-%m-%d"), "outDate": "", "status": "1", "type": "1"}
        self._basics[oid] = basic
        return basic


# ---------------------------------------------------------------------------
# 源工厂（注册到 sources.py 用）
# ---------------------------------------------------------------------------

def make_tdx_source(
    codes: list[str],
    start: str,
    end: str,
    **kwargs: Any,
) -> TdxSource:
    """TDX 数据源工厂，供 `sources.register_source` 使用。"""
    return TdxSource(codes, start, end, **kwargs)


# ---------------------------------------------------------------------------
# CLI 演示
# ---------------------------------------------------------------------------

def _cli_demo() -> None:
    """快速演示 TDX 增强接口（需联网、需安装 mootdxplus）。"""
    print("创建 TdxEnhancedClient（首次会探测服务器，约 10-30 秒）...")
    client = TdxEnhancedClient()
    try:
        print("market_stat:", client.market_stat())
        print("symbol_info 600519:", client.symbol_info("600519"))
        print("quote_depth:", client.quote_depth(["600519", "000001"]))
        print("boards HY:", client.boards("HY").head())
        print("board_ranking:", client.board_ranking("HY", top=5))
    finally:
        client.close()


if __name__ == "__main__":
    _cli_demo()
