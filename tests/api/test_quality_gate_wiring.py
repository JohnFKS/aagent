"""质检闸门确实挂在回测入口上:脏数据不得进入子进程撮合。"""

from __future__ import annotations

import pytest

from stubs import GOOD_CODE

START, END = "2024-01-02", "2024-06-28"


def test_run_backtest_refuses_dirty_bundle(synthetic_bundle, monkeypatch):
    from aquant.data import quality as q
    from aquant.runner.backtest import run_backtest

    report = q.QualityReport()
    report.add("error", "ZERO_VOLUME_NOT_SUSPENDED", "非停牌日成交量为零", oid="000001.XSHE")
    monkeypatch.setattr(q, "validate_bundle", lambda _bundle: report)

    with pytest.raises(q.DataQualityError) as exc:
        run_backtest(GOOD_CODE, START, END, bundle_path=synthetic_bundle)
    assert "ZERO_VOLUME_NOT_SUSPENDED" in str(exc.value)
