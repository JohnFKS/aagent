"""代码归一化:拒绝截断与歧义(移植自 a-stock-data 的纪律)。"""

from __future__ import annotations

import pytest

from aquant.data.symbol import (
    SymbolError, get_prefix, norm_ticker, normalize_oid, to_joinquant, to_oid,
)


@pytest.mark.parametrize("raw, digits", [
    ("688017", "688017"), ("SH688017", "688017"), ("sh688017", "688017"),
    ("688017.SH", "688017"), ("688017.sh", "688017"), ("BJ920982", "920982"),
    ("600519.XSHG", "600519"), ("000001.XSHE", "000001"),
    ("000016.SH", "000016"), ("sz000016", "000016"),
])
def test_norm_ticker(raw, digits):
    assert norm_ticker(raw) == digits


@pytest.mark.parametrize("bad", [
    "6005190", "foo600519bar", "SH000001.SZ", "SZ600519", "600519.XSHE",
    "茅台", "", "60051",
])
def test_norm_ticker_rejects(bad):
    with pytest.raises(SymbolError):
        norm_ticker(bad)


def test_stock_only_rejects_sh_index():
    with pytest.raises(SymbolError):
        norm_ticker("sh000001", stock_only=True)
    with pytest.raises(SymbolError):
        norm_ticker("000001.SH", stock_only=True)


def test_prefix_and_market_of_index_vs_stock():
    assert get_prefix("sh000001") == "sh"
    assert get_prefix("000001") == "sz"
    assert get_prefix("000016.SH") == "sh"
    assert get_prefix("600519") == "sh"
    assert get_prefix("920982") == "bj"
    assert to_joinquant("sh000001") == "000001.XSHG"
    assert to_joinquant("000001") == "000001.XSHE"


def test_to_oid_bj_and_validate_existing():
    assert to_oid("920982") == "920982.BJ"
    assert normalize_oid("600519") == "600519.XSHG"
    assert normalize_oid("000001.XSHE") == "000001.XSHE"
    assert normalize_oid("600519.SH") == "600519.XSHG"
    with pytest.raises(SymbolError):
        normalize_oid("600519.XSHE")
    with pytest.raises(SymbolError):
        normalize_oid("600519.NYSE")
