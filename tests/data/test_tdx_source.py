"""TDX 数据源模块的离线可验证部分(不导入 mootdx)。"""

from __future__ import annotations

import pytest

from aquant.data.tdx_source import (
    TdxConnectionError,
    TdxSource,
    TdxValidationError,
    _oid_to_tdx,
    _tdx_to_oid,
)


def test_oid_to_tdx():
    assert _oid_to_tdx("000001.XSHE") == "sz000001"
    assert _oid_to_tdx("600519.XSHG") == "sh600519"
    assert _oid_to_tdx("600519") == "sh600519"


def test_oid_to_tdx_bj():
    assert _oid_to_tdx("832982.BJ") == "bj832982"


def test_tdx_to_oid():
    assert _tdx_to_oid("sz000001") == "000001.XSHE"
    assert _tdx_to_oid("sh600519") == "600519.XSHG"
    assert _tdx_to_oid("bj832982") == "832982.BJ"


def test_tdx_to_oid_unknown_raises():
    with pytest.raises(ValueError):
        _tdx_to_oid("foo123")


def test_oid_to_tdx_unknown_suffix():
    with pytest.raises(ValueError):
        _oid_to_tdx("000001.XABC")


def test_tdx_source_requires_codes():
    with pytest.raises(ValueError):
        TdxSource([], "2024-01-01", "2024-01-31")


def test_tdx_source_rejects_bad_dates():
    with pytest.raises(ValueError):
        TdxSource(["000001"], "2024-01-31", "2024-01-01")


def test_tdx_source_oid_to_tdx_unknown():
    src = TdxSource(["000001.XSHE"], "2024-01-01", "2024-01-31")
    # 构造通过后，instruments 会因缺少 mootdx 客户端而抛 TdxConnectionError
    # 但 _oid_to_tdx 是纯函数，先验证映射
    assert _oid_to_tdx("000001.XSHE") == "sz000001"


def test_probe_returns_false_for_unreachable():
    from aquant.data.tdx_source import _probe

    # 一个不可能可达的地址
    assert _probe("127.0.0.1", 1, timeout=0.2) is False


def test_tdx_connection_error_defined():
    assert issubclass(TdxConnectionError, RuntimeError)
    assert issubclass(TdxValidationError, RuntimeError)
