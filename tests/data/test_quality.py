"""回测前数据质量闸门测试(全离线、合成数据)。

核心回归:成交量 0 但非停牌日必须拒绝;停牌日的 0 量必须放行。
bundle 用例手工搭一个最小 RQAlpha 结构(h5 结构化数组 + trading_dates.npy),
不联网、不导入 rqalpha。
"""

from __future__ import annotations

import json
from pathlib import Path

import h5py
import numpy as np
import pandas as pd
import pytest

from aquant.data.quality import (
    DataQualityError,
    QualityConfig,
    QualityReport,
    main,
    validate_bars,
    validate_bundle,
)

DATES = pd.bdate_range("2024-01-02", periods=6)

_BAR_DTYPE = np.dtype([
    ("datetime", np.int64),
    ("open", np.float64),
    ("high", np.float64),
    ("low", np.float64),
    ("close", np.float64),
    ("volume", np.float64),
    ("total_turnover", np.float64),
    ("limit_up", np.float64),
    ("limit_down", np.float64),
])


def _int8(value) -> int:
    ts = pd.Timestamp(value)
    return int(ts.year * 10000 + ts.month * 100 + ts.day)


def _frame(dates=None, close=None, volume=None, **overrides) -> pd.DataFrame:
    """6 列齐全、OHLC 自洽、成交量正常的干净日线;可按需覆盖。"""
    dates = DATES if dates is None else pd.DatetimeIndex(dates)
    n = len(dates)
    close = np.full(n, 10.0) if close is None else np.asarray(close, dtype=np.float64)
    volume = np.full(n, 1_000_000.0) if volume is None else np.asarray(volume, dtype=np.float64)
    df = pd.DataFrame(
        {
            "open": close * 0.99,
            "high": close * 1.02,
            "low": close * 0.98,
            "close": close,
            "volume": volume,
            "total_turnover": close * volume,
        },
        index=pd.DatetimeIndex(dates),
    )
    for col, values in overrides.items():
        df[col] = values
    return df


def _bar_array(dates, volume=None, close=None) -> np.ndarray:
    """最小 bundle 中的单只合约日线(RQAlpha 同款 14 位 datetime)。"""
    dates = pd.DatetimeIndex(dates)
    n = len(dates)
    close = np.full(n, 10.0) if close is None else np.asarray(close, dtype=np.float64)
    volume = np.full(n, 1_000_000.0) if volume is None else np.asarray(volume, dtype=np.float64)
    arr = np.empty(n, dtype=_BAR_DTYPE)
    arr["datetime"] = [int(d.strftime("%Y%m%d%H%M%S")) for d in dates]
    arr["open"] = close * 0.99
    arr["high"] = close * 1.02
    arr["low"] = close * 0.98
    arr["close"] = close
    arr["volume"] = volume
    arr["total_turnover"] = close * volume
    arr["limit_up"] = close * 1.1
    arr["limit_down"] = close * 0.9
    return arr


def _make_bundle(root: Path, *, dirty: bool = False) -> Path:
    """手搭 tiny bundle:2 股票 + 1 基金;indexes.h5 全 0 量用于验证被跳过。"""
    root.mkdir(parents=True, exist_ok=True)
    dates = DATES[:5]
    np.save(root / "trading_dates.npy",
            np.array([_int8(d) for d in dates], dtype=np.int64), allow_pickle=False)

    if dirty:
        vol = np.full(len(dates), 1_000_000.0)
        vol[2] = 0.0  # 2024-01-04 成交量 0,停牌集合不含此日 → 必须报错
        second_dates, second_vol = dates, vol
        suspended = np.array([_int8(dates[0])], dtype=np.int64)  # 无关的停牌日
    else:
        second_dates = dates.delete(2)  # 2024-01-04 停牌 → 日历缺口被豁免
        second_vol = np.full(len(second_dates), 1_000_000.0)
        suspended = np.array([_int8(dates[2])], dtype=np.int64)

    with h5py.File(root / "stocks.h5", "w") as h5:
        h5.create_dataset("000001.XSHE", data=_bar_array(dates))
        h5.create_dataset("000002.XSHE", data=_bar_array(second_dates, volume=second_vol))
    with h5py.File(root / "funds.h5", "w") as h5:
        h5.create_dataset("510300.XSHG", data=_bar_array(dates))
    with h5py.File(root / "suspended_days.h5", "w") as h5:
        h5.create_dataset("000002.XSHE", data=suspended)
    with h5py.File(root / "indexes.h5", "w") as h5:  # 合成基准 0 量,不应被检查
        h5.create_dataset("000001.XSHG", data=_bar_array(dates, volume=np.zeros(len(dates))))
    with h5py.File(root / "futures.h5", "w"):
        pass
    return root


def _codes(report: QualityReport) -> set[str]:
    return {f.code for f in report.findings}


class TestValidateBars:
    def test_clean_frame_no_findings(self):
        report = validate_bars(_frame())
        assert report.ok
        assert report.findings == []
        assert report.errors == [] and report.warnings == []

    def test_empty_frame(self):
        report = validate_bars(pd.DataFrame())
        assert not report.ok
        assert "EMPTY_FRAME" in _codes(report)

    def test_duplicate_and_unsorted_dates(self):
        df = _frame()
        dup = pd.concat([df.iloc[:1], df])
        codes = _codes(validate_bars(dup))
        assert "DUPLICATE_DATES" in codes
        assert "UNSORTED_DATES" not in codes  # 首行重复仍保持升序
        codes = _codes(validate_bars(df.iloc[::-1]))
        assert "UNSORTED_DATES" in codes

    def test_missing_columns(self):
        report = validate_bars(_frame().drop(columns=["volume", "close"]))
        assert "MISSING_COLUMNS" in _codes(report)
        finding = next(f for f in report.findings if f.code == "MISSING_COLUMNS")
        assert "volume" in finding.message and "close" in finding.message

    def test_non_datetime_index(self):
        df = _frame()
        df.index = pd.Index([str(d.date()) for d in DATES])
        assert validate_bars(df).ok  # 'YYYY-MM-DD' 字符串可归一
        df.index = pd.Index(["not-a-date"] * len(df))
        assert "INDEX_INVALID" in _codes(validate_bars(df))

    def test_missing_values_ratio_threshold(self):
        df = _frame()
        df["total_turnover"] = np.nan  # 6/36 = 16.7%
        report = validate_bars(df)
        assert "MISSING_VALUES" in _codes(report)
        assert not report.ok
        assert validate_bars(df, config=QualityConfig(max_missing_ratio=0.5)).ok

    def test_zero_volume_not_suspended_is_error(self):
        """视频核心事故:源返回空 → 成交量 0 且非停牌 → 拒绝。"""
        df = _frame(volume=[1e6, 0, 1e6, 1e6, 1e6, 1e6])
        report = validate_bars(df, oid="000001.XSHE")
        assert not report.ok
        finding = next(f for f in report.errors if f.code == "ZERO_VOLUME_NOT_SUSPENDED")
        assert finding.oid == "000001.XSHE"
        assert finding.date == "2024-01-03"
        assert "0" in finding.message

    def test_zero_volume_on_suspended_day_is_ok(self):
        df = _frame(volume=[1e6, 0, 1e6, 1e6, 1e6, 1e6])
        report = validate_bars(df, suspended=[_int8(DATES[1])])
        assert report.ok
        assert "ZERO_VOLUME_NOT_SUSPENDED" not in _codes(report)

    def test_zero_volume_with_suspension_as_strings(self):
        df = _frame(volume=[1e6, 0, 1e6, 1e6, 1e6, 1e6])
        assert validate_bars(df, suspended=[str(DATES[1].date())]).ok

    def test_non_positive_close(self):
        df = _frame(close=[10, 10, 0, 10, -1, 10])
        finding = next(f for f in validate_bars(df).errors if f.code == "NON_POSITIVE_CLOSE")
        assert finding.date == "2024-01-04"
        assert "2" in finding.message

    def test_negative_volume(self):
        df = _frame(volume=[1e6, -5, 1e6, 1e6, 1e6, 1e6])
        assert "NEGATIVE_VOLUME" in _codes(validate_bars(df))

    def test_ohlc_inconsistency(self):
        df = _frame()
        df.loc[df.index[1], "high"] = 9.0
        assert "OHLC_HIGH_TOO_LOW" in _codes(validate_bars(df))
        df = _frame()
        df.loc[df.index[1], "low"] = 11.0
        assert "OHLC_LOW_TOO_HIGH" in _codes(validate_bars(df))
        df = _frame()
        df.loc[df.index[1], ["high", "low"]] = [9.0, 11.0]
        assert "OHLC_HIGH_LOW_INVERTED" in _codes(validate_bars(df))
        assert validate_bars(df, config=QualityConfig(check_ohlc=False)).ok

    def test_checks_can_be_disabled(self):
        df = _frame(close=[10, 0, 0, 0, 0, 0], volume=[1e6, -1, 0, 1e6, 1e6, 1e6])
        codes = _codes(validate_bars(df, suspended=[_int8(DATES[2])], config=QualityConfig(
            require_positive_close=False, require_nonnegative_volume=False,
            check_ohlc=False,
        )))
        assert not ({"NON_POSITIVE_CLOSE", "NEGATIVE_VOLUME", "ZERO_VOLUME_NOT_SUSPENDED"} & codes)
        # 零成交量必须靠停牌集合豁免,负量开关不能顺带关掉它
        assert "ZERO_VOLUME_NOT_SUSPENDED" in _codes(validate_bars(df))

    def test_extreme_return_warning_by_default(self):
        close = [10.0, 10.0, 13.0, 13.0, 13.0, 13.0]  # +30% > 22%
        report = validate_bars(_frame(close=close))
        finding = next(f for f in report.warnings if f.code == "EXTREME_DAILY_RETURN")
        assert finding.date == "2024-01-04"
        assert report.ok  # 警告不阻断
        strict = validate_bars(_frame(close=close),
                               config=QualityConfig(outlier_severity="error"))
        assert "EXTREME_DAILY_RETURN" in {f.code for f in strict.errors}
        assert not strict.ok
        loose = validate_bars(_frame(close=close),
                              config=QualityConfig(max_abs_daily_return=0.5))
        assert "EXTREME_DAILY_RETURN" not in _codes(loose)

    def test_calendar_gap_and_suspension(self):
        df = _frame(dates=DATES.delete(2))
        calendar = [_int8(d) for d in DATES]
        report = validate_bars(df, calendar=calendar)
        finding = next(f for f in report.warnings if f.code == "CALENDAR_GAP")
        assert finding.date == "2024-01-04"
        assert report.ok
        assert validate_bars(df, calendar=calendar,
                             suspended=[_int8(DATES[2])]).findings == []
        assert validate_bars(df, calendar=[str(d.date()) for d in DATES]).warnings
        strict = validate_bars(df, calendar=calendar,
                               config=QualityConfig(continuity_severity="error"))
        assert "CALENDAR_GAP" in {f.code for f in strict.errors}
        assert validate_bars(df, calendar=calendar,
                             config=QualityConfig(check_calendar=False)).findings == []

    @pytest.mark.parametrize("field,value", [
        ("outlier_severity", "fatal"),
        ("continuity_severity", "fatal"),
        ("max_missing_ratio", 1.5),
        ("max_abs_daily_return", 0.0),
    ])
    def test_invalid_config_rejected(self, field, value):
        with pytest.raises(ValueError):
            QualityConfig(**{field: value})


class TestReport:
    def test_serialization_and_properties(self):
        report = QualityReport()
        report.add("warning", "CALENDAR_GAP", "缺 1 天", date="2024-01-04")
        err = report.add("error", "ZERO_VOLUME_NOT_SUSPENDED", "零成交", oid="000001.XSHE")
        assert not report.ok
        assert len(report.errors) == 1 and len(report.warnings) == 1
        assert err.to_dict() == {
            "severity": "error", "code": "ZERO_VOLUME_NOT_SUSPENDED",
            "message": "零成交", "oid": "000001.XSHE", "date": None,
        }
        data = report.to_dict()
        assert data["ok"] is False and data["n_errors"] == 1 and data["n_warnings"] == 1
        assert [f["code"] for f in data["findings"]] == ["CALENDAR_GAP", "ZERO_VOLUME_NOT_SUSPENDED"]
        assert "ZERO_VOLUME_NOT_SUSPENDED" in str(err)
        assert "未通过" in str(report)

    def test_raise_if_errors(self):
        report = QualityReport()
        report.add("warning", "CALENDAR_GAP", "缺 1 天")
        report.raise_if_errors()  # 纯警告可放行
        report.add("error", "ZERO_VOLUME_NOT_SUSPENDED", "零成交")
        with pytest.raises(DataQualityError) as exc:
            report.raise_if_errors()
        assert "ZERO_VOLUME_NOT_SUSPENDED" in str(exc.value)
        assert exc.value.report is report


class TestValidateBundle:
    def test_clean_bundle(self, tmp_path):
        report = validate_bundle(_make_bundle(tmp_path / "clean"))
        assert report.findings == [], [str(f) for f in report.findings]
        assert report.ok

    def test_dirty_bundle_flags_non_suspended_zero_volume(self, tmp_path):
        report = validate_bundle(_make_bundle(tmp_path / "dirty", dirty=True))
        finding = next(f for f in report.errors if f.code == "ZERO_VOLUME_NOT_SUSPENDED")
        assert finding.oid == "000002.XSHE"
        assert finding.date == "2024-01-04"

    def test_funds_are_checked_and_indexes_skipped(self, tmp_path):
        bundle = _make_bundle(tmp_path / "bundle")
        # indexes.h5 全 0 量:若被当成真实合约会产出 5 条错误
        assert not any(f.oid == "000001.XSHG" for f in validate_bundle(bundle).findings)
        # 删掉 funds.h5 → 报缺失而不是静默通过;清掉 stocks.h5 数据 → NO_BARS_FOUND
        (bundle / "funds.h5").unlink()
        assert "BAR_STORE_MISSING" in _codes(validate_bundle(bundle))
        (bundle / "stocks.h5").unlink()
        assert "NO_BARS_FOUND" in _codes(validate_bundle(bundle))

    def test_max_instruments(self, tmp_path):
        bundle = _make_bundle(tmp_path / "dirty", dirty=True)
        assert not validate_bundle(bundle).ok
        limited = validate_bundle(bundle, max_instruments=1)
        assert limited.ok  # 按 oid 排序只查第一只(干净)
        assert "INSTRUMENT_LIMIT" in _codes(limited)

    def test_missing_optional_files_graceful(self, tmp_path):
        root = tmp_path / "minimal"
        root.mkdir()
        with h5py.File(root / "stocks.h5", "w") as h5:
            h5.create_dataset("000001.XSHE", data=_bar_array(DATES[:3]))
        report = validate_bundle(root)
        codes = _codes(report)
        assert {"CALENDAR_MISSING", "SUSPENSIONS_UNAVAILABLE", "BAR_STORE_MISSING"} <= codes
        assert report.ok  # 只有警告

    def test_missing_bundle_dir(self, tmp_path):
        report = validate_bundle(tmp_path / "nope")
        assert "BUNDLE_MISSING" in _codes(report)
        assert not report.ok

    def test_unparseable_suspension_file_graceful(self, tmp_path):
        bundle = _make_bundle(tmp_path / "bad-susp")
        (bundle / "suspended_days.h5").write_text("not h5", encoding="utf-8")
        report = validate_bundle(bundle)
        assert "SUSPENSIONS_UNREADABLE" in _codes(report)
        assert report.ok

    def test_config_propagated_to_bundle(self, tmp_path):
        root = tmp_path / "jump"
        root.mkdir()
        np.save(root / "trading_dates.npy",
                np.array([_int8(d) for d in DATES[:3]], dtype=np.int64), allow_pickle=False)
        with h5py.File(root / "stocks.h5", "w") as h5:
            h5.create_dataset("000001.XSHE", data=_bar_array(
                DATES[:3], close=[10.0, 10.0, 13.0]))
        loose = validate_bundle(root)
        assert "EXTREME_DAILY_RETURN" in {f.code for f in loose.warnings}
        assert loose.ok
        strict = validate_bundle(
            root, config=QualityConfig(outlier_severity="error", max_abs_daily_return=0.2)
        )
        assert "EXTREME_DAILY_RETURN" in {f.code for f in strict.errors}
        assert not strict.ok


class TestCLI:
    def test_cli_exit_codes_and_output(self, tmp_path, capsys):
        clean = _make_bundle(tmp_path / "clean")
        dirty = _make_bundle(tmp_path / "dirty", dirty=True)
        assert main([str(clean)]) == 0
        assert "质量检查:通过" in capsys.readouterr().out
        assert main([str(dirty)]) == 1
        out = capsys.readouterr().out
        assert "ZERO_VOLUME_NOT_SUSPENDED" in out
        assert "000002.XSHE 2024-01-04" in out

    def test_cli_json_and_flags(self, tmp_path, capsys):
        dirty = _make_bundle(tmp_path / "dirty", dirty=True)
        assert main([str(dirty), "--json", "--max-missing-ratio", "0.1",
                     "--max-abs-daily-return", "0.3", "--max-instruments", "10"]) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is False and data["n_errors"] == 1
        assert any(f["code"] == "ZERO_VOLUME_NOT_SUSPENDED" for f in data["findings"])
        # max-instruments=1 只查第一只干净合约 → 退出码 0(截断仅警告)
        assert main([str(dirty), "--json", "--max-instruments", "1"]) == 0
        limited = json.loads(capsys.readouterr().out)
        assert limited["n_warnings"] >= 1
