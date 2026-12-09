"""A 股代码归一化(移植自 a-stock-data,保留原作者署名与 Apache-2.0 声明)。

来源:Simon Lin / @linsizhen <simonlin0423@gmail.com>,
https://github.com/simonlin1212/a-stock-data —— SKILL.md §「市场前缀规则 / Ticker 格式归一化」,
Apache License 2.0。本文件按本项目需要做了裁剪与适配(聚宽 oid、BJ 后缀)。

为什么必须严格:
- `re.search(r"\\d{6}")` 会把 `6005190`、`foo600519bar` 截成 600519 —— 拿到别的股票数据;
- `sh000001`(上证指数) 与 `sz000001`(平安银行) 同号段,丢掉市场标识就选错标的;
- 北交所老号段 43/83/87 会返回成交量 0 的僵尸报价,现行号段是 92x。

本模块只做**字符串归一化与歧义拒绝**,不访问网络、不缓存 mtime。
"""

from __future__ import annotations

import re

__all__ = [
    "SH_INDEX", "get_prefix", "norm_ticker", "to_joinquant", "to_oid",
    "normalize_oid", "market_of_oid", "SymbolError",
]

# 沪市 000xxx 指数白名单(与深市个股同段,必须显式区分)
SH_INDEX = frozenset({"000300", "000905", "000016", "000688", "000852", "000010"})

_TICKER_RE = re.compile(
    r"^(?:(sh|sz|bj)(\d{6})|(\d{6})(?:\.(sh|sz|bj|xshg|xshe))?)$",
    re.IGNORECASE,
)
_JQ_SUFFIX = {"xshg": "sh", "xshe": "sz"}


class SymbolError(ValueError):
    """代码格式错误或市场标识自相矛盾:必须拒绝,绝不猜一个代码。"""


def get_prefix(code: str) -> str:
    """6 位代码 → 市场前缀 sh/sz/bj;显式前缀/后缀透传以消歧。"""
    c = str(code).strip().lower()
    if c.endswith((".sh", ".sz", ".bj")):
        return c[-2:]
    if c.endswith((".xshg", ".xshe")):
        return "sh" if c.endswith(".xshg") else "sz"
    if c.startswith(("sh", "sz", "bj")):
        return c[:2]
    if c.startswith("92"):           # 北交所 2024-10 起新号段,先于 9x 判断
        return "bj"
    if c.startswith(("5", "6", "9")):  # 沪 ETF/LOF、个股、B 股
        return "sh"
    if c.startswith(("4", "8")):      # 北交所老号段(僵尸报价风险,仅做识别)
        return "bj"
    if c in SH_INDEX:
        return "sh"
    return "sz"


def _natural_market(digits: str) -> str:
    if digits.startswith(("4", "8", "92")):
        return "bj"
    if digits[0] in ("5", "6", "9"):
        return "sh"
    return "sz"


def norm_ticker(code: str, *, stock_only: bool = False) -> str:
    """任意受支持写法 → 纯 6 位数字;非法输入抛 :class:`SymbolError`。

    ``stock_only=True`` 时拒绝沪市 000xxx 指数(避免把上证指数当成平安银行取个股数据)。
    """
    raw = str(code).strip()
    m = _TICKER_RE.match(raw)
    if not m:
        raise SymbolError(
            f"无法把 {code!r} 解析为 6 位股票代码;支持 600519 / SH600519 / "
            "600519.SH / 600519.XSHG(前缀与后缀二选一)"
        )
    digits = m.group(2) or m.group(3)
    market = (m.group(1) or m.group(4) or "").lower()
    market = _JQ_SUFFIX.get(market, market)
    if market:
        if digits.startswith("000"):
            if market == "bj":
                raise SymbolError(f"{code!r}:000xxx 不属北交所,市场标识矛盾")
            if stock_only and market == "sh":
                # 沪市不存在 000xxx 个股;不拦会把上证指数当成深市个股
                raise SymbolError(f"{code!r} 指向沪市指数而非个股,本接口只服务个股")
        else:
            natural = _natural_market(digits)
            if market != natural:
                raise SymbolError(
                    f"{code!r} 的市场标识与号段矛盾:{digits} 属 {natural} 市,不是 {market} 市"
                )
    return digits


def to_joinquant(code: str) -> str:
    """→ 聚宽/RQAlpha 风格 oid(600519.XSHG / 000001.XSHE);BJ 无公开后缀,拒绝猜测。"""
    digits, market = norm_ticker(code), get_prefix(code)
    if market == "bj":
        raise SymbolError(f"{code!r} 是北交所证券;聚宽/RQAlpha 无公开后缀,不做转换")
    return f"{digits}.{'XSHG' if market == 'sh' else 'XSHE'}"


def to_oid(code: str) -> str:
    """→ 本项目 oid(支持 .BJ):与 to_joinquant 相同,但北交所保留 .BJ。"""
    digits, market = norm_ticker(code), get_prefix(code)
    if market == "bj":
        return f"{digits}.BJ"
    return f"{digits}.{'XSHG' if market == 'sh' else 'XSHE'}"


def normalize_oid(code: str) -> str:
    """已是 oid 则原样返回(先校验),裸代码则补后缀。用于 CLI/API 输入边界。"""
    text = str(code).strip()
    if "." in text:
        digits = norm_ticker(text)           # 校验前缀/后缀是否自相矛盾
        suffix = text.rsplit(".", 1)[1].upper()
        if suffix not in ("XSHG", "XSHE", "BJ", "SH", "SZ"):
            raise SymbolError(f"不支持的交易所后缀 {suffix!r}")
        if suffix in ("SH", "SZ"):
            suffix = "XSHG" if suffix == "SH" else "XSHE"
        expected = to_oid(digits)
        if suffix != expected.rsplit(".", 1)[1]:
            raise SymbolError(f"{code!r} 的市场后缀与号段矛盾,应为 {expected}")
        return expected
    return to_oid(text)


def market_of_oid(oid: str) -> str:
    suffix = str(oid).rsplit(".", 1)[-1].lower()
    return {"xshg": "sh", "sh": "sh", "xshe": "sz", "sz": "sz", "bj": "bj"}.get(suffix, "")
