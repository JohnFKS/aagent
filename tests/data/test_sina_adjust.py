"""新浪复权因子作为独立校验源(移植自 a-stock-data)。"""

from __future__ import annotations

import pandas as pd
import pytest

from aquant.data.sina_adjust import SinaFactorError, sina_adjust_factor, verify_factor_series


class _Text:
    def __init__(self, text):
        self.text = text


class _Client:
    def __init__(self, payload):
        self.payload = payload
        self.urls = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        return _Text(self.payload)


PAYLOAD = (
    'var sh600519hfq={"data":['
    '{"d":"2024-01-02","f":1.5},'
    '{"d":"2024-01-03","f":1.5},'
    '{"d":"2024-01-04","f":2.0}'
    ']};/* base64 comment */'
)


def test_parses_trailing_comment_and_returns_ladder():
    df = sina_adjust_factor("600519.XSHG", client=_Client(PAYLOAD))
    assert list(df["factor"]) == [1.5, 1.5, 2.0]
    assert str(df["date"].iloc[0]) == "2024-01-02"


def test_empty_and_malformed_factor_fail_loud():
    with pytest.raises(SinaFactorError):
        sina_adjust_factor("600519", client=_Client('var sh600519hfq={"data":[]}'))
    with pytest.raises(SinaFactorError):
        sina_adjust_factor("600519", client=_Client("no json here"))


def test_ambiguous_symbol_rejected():
    with pytest.raises(SinaFactorError):
        sina_adjust_factor("SH000001.SZ", client=_Client(PAYLOAD))


def test_verify_series_matches_and_detects_wrong_factor():
    good = pd.Series([1.5, 1.5, 2.0], index=pd.to_datetime([
        "2024-01-02", "2024-01-03", "2024-01-04",
    ]))
    ok = verify_factor_series("600519", good, client=_Client(PAYLOAD))
    assert ok["ok"] is True and ok["overlap_days"] == 3

    bad = pd.Series([1.0, 1.0, 1.0], index=good.index)
    report = verify_factor_series("600519", bad, client=_Client(PAYLOAD))
    assert report["ok"] is False
    assert report["ratio_spread"] > 0.02
