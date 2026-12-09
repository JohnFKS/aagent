"""从 a-stock-data 移植的僵尸报价检测回归。"""

from __future__ import annotations

import pandas as pd

from aquant.data.quality import WARNING, validate_bars


def _frame(closes, volumes):
    return pd.DataFrame(
        {
            "open": closes, "high": [c * 1.01 for c in closes],
            "low": [c * 0.99 for c in closes], "close": closes,
            "volume": volumes, "total_turnover": [c * v for c, v in zip(closes, volumes)],
        },
        index=pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"]),
    )


def test_frozen_quote_is_flagged():
    df = _frame([10.0, 10.0, 10.5], [1000, 0, 1000])
    report = validate_bars(df, oid="832982.BJ")
    codes = [f.code for f in report.findings]
    assert "ZERO_VOLUME_NOT_SUSPENDED" in codes
    assert "STALE_FROZEN_QUOTE" in codes
    stale = next(f for f in report.findings if f.code == "STALE_FROZEN_QUOTE")
    assert stale.severity == WARNING


def test_suspension_exempts_frozen_quote():
    df = _frame([10.0, 10.0, 10.5], [1000, 0, 1000])
    suspended = [20240103]
    report = validate_bars(df, oid="000001.XSHE", suspended=suspended)
    assert not any(f.code == "STALE_FROZEN_QUOTE" for f in report.findings)
