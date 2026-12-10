"""新浪复权因子:作为**独立第三方校验源**,不是回测主力(算法移植自 a-stock-data)。

来源:Simon Lin / @linsizhen, https://github.com/simonlin1212/a-stock-data,
Apache License 2.0(见 THIRD_PARTY_NOTICES.md)。

为什么需要它:本项目默认 Baostock 因子由 hfq/raw 派生,Tushare 120 积分账号根本没有
adj_factor 权限。一个完全独立的因子序列能发现"源把自己的因子算错了"这类静默事故。

严格纪律:
- 响应末尾带 `/* base64 */` 注释,不能用 `$` 锚定正则;从第一个 `{` 起 raw_decode;
- 因子为空 / 缺失关键列 / 有 0 值 → 抛错,绝不返回"因子=1.0";
- 只返回"生效日 → 因子"阶梯,不返回复权后的价格(避免混入口径);
- 不做自动 ffill:对齐与缺失策略由调用方显式决定。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pandas as pd

from aquant.data.http_policy import ThrottledClient
from aquant.data.symbol import SymbolError, get_prefix, norm_ticker

__all__ = [
    "SinaFactorError", "sina_adjust_factor", "verify_factor_series", "verify_bundle_factors",
]

_URL = "https://finance.sina.com.cn/realstock/company/{symbol}/{kind}.js"
_HEADERS = {"Referer": "https://finance.sina.com.cn/"}


class SinaFactorError(RuntimeError):
    """新浪因子不可用或格式变化:必须显式失败,不得当作"无除权事件"。"""


def _symbol(oid: str) -> str:
    raw = str(oid).strip()
    try:
        digits = norm_ticker(raw)      # 严格拒绝歧义/矛盾写法
    except SymbolError as exc:
        raise SinaFactorError(str(exc)) from exc
    m = re.match(r"^(sh|sz|bj)", raw, re.I) or re.search(r"\.(sh|sz|bj|xshg|xshe)$", raw, re.I)
    if m:
        prefix = {"xshg": "sh", "xshe": "sz"}.get(m.group(1).lower(), m.group(1).lower())
    else:
        prefix = get_prefix(digits)
    if prefix == "bj":
        raise SinaFactorError("新浪复权因子不覆盖北交所标的")
    return f"{prefix}{digits}"


def sina_adjust_factor(
    oid: str, *, kind: str = "hfq", client: Any | None = None,
) -> pd.DataFrame:
    """取单只标的的复权因子阶梯,列 ``date / factor``(基金另含 split/dividend)。"""
    if kind not in ("qfq", "hfq"):
        raise ValueError(f"kind 只能是 qfq/hfq,收到 {kind!r}")
    http = client if client is not None else ThrottledClient(min_interval=1.0, headers=_HEADERS)
    response = http.get(_URL.format(symbol=_symbol(oid), kind=kind), timeout=15)
    text = response.text if hasattr(response, "text") else str(response)
    brace = text.find("{")
    if brace < 0:
        raise SinaFactorError(f"新浪因子响应无 JSON({oid}/{kind}):{text[:120]}")
    try:
        data, _ = json.JSONDecoder().raw_decode(text[brace:])
    except json.JSONDecodeError as exc:
        raise SinaFactorError(f"新浪因子 JSON 解析失败({oid}/{kind}):{exc}") from exc

    rows: list[dict[str, Any]] = []
    for item in data.get("data") or []:
        try:
            row: dict[str, Any] = {
                "date": pd.to_datetime(str(item["d"])).date(),
                "factor": float(item["f"]),
            }
            if "s" in item or "u" in item:
                row["split"] = float(item["s"])
                row["dividend"] = float(item["u"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SinaFactorError(f"新浪因子行格式异常({oid}/{kind}):{exc}") from exc
        if row["factor"] <= 0:
            raise SinaFactorError(f"新浪因子非正({oid}/{kind}/{row['date']})")
        rows.append(row)
    if not rows:
        raise SinaFactorError(f"新浪因子为空({oid}/{kind}),不得当作无除权事件")
    return pd.DataFrame(rows).sort_values("date").reset_index(drop=True)


def verify_factor_series(
    oid: str,
    factor: pd.Series,
    *,
    end: str | None = None,
    tolerance: float = 0.02,
    client: Any | None = None,
) -> dict[str, Any]:
    """把源因子与新浪 hfq 因子对照,返回结构化报告(偏差超容差即 ``ok=False``)。"""
    if factor.empty:
        raise SinaFactorError(f"{oid}:待校验因子序列为空")
    ref = sina_adjust_factor(oid, kind="hfq", client=client)
    ref_series = pd.Series(
        ref["factor"].to_numpy(), index=pd.DatetimeIndex(ref["date"])
    ).sort_index()
    if end:
        ref_series = ref_series[ref_series.index <= pd.Timestamp(end)]
    common = factor.index.intersection(ref_series.index)
    if len(common) < 2:
        raise SinaFactorError(f"{oid}:与新浪因子重叠日期不足 2 天,无法校验")
    mine = factor.reindex(common).astype(float)
    theirs = ref_series.reindex(common).astype(float)
    # 新浪 hfq 因子可能整体差一个常数倍(起点不同),用比值的一致性判断口径是否正确
    ratio = (mine / theirs).dropna()
    spread = float((ratio.max() - ratio.min()) / ratio.mean()) if len(ratio) else float("inf")
    return {
        "oid": oid,
        "ok": spread <= tolerance,
        "overlap_days": len(common),
        "ratio_spread": round(spread, 6),
        "tolerance": tolerance,
        "source": "sina_hfq",
    }


def verify_bundle_factors(
    bundle: str | Path,
    oids: list[str],
    *,
    end: str | None = None,
    tolerance: float = 0.02,
    client: Any | None = None,
) -> list[dict[str, Any]]:
    """校验已构建 bundle 的 ex_cum_factor 段表(RQAlpha 格式:start_date→factor)。"""
    import h5py
    import numpy as np

    path = Path(bundle) / "ex_cum_factor.h5"
    if not path.exists():
        raise SinaFactorError(f"bundle 缺少 ex_cum_factor.h5:{path}")
    out: list[dict[str, Any]] = []
    with h5py.File(path, "r") as f:
        for oid in oids:
            if oid not in f:
                out.append({"oid": oid, "ok": False, "error": "bundle 缺少该合约的复权因子段"})
                continue
            raw = np.asarray(f[oid])
            dates = pd.to_datetime(
                [str(int(v))[:8] for v in raw["start_date"]], format="%Y%m%d"
            )
            series = pd.Series(np.asarray(raw["factor"], dtype=float), index=dates).sort_index()
            out.append(verify_factor_series(
                oid, series, end=end, tolerance=tolerance, client=client
            ))
    return out
