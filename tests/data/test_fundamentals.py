"""PIT 财务数据存储测试:全程离线,日期对齐、不可变、纯函数读取。

覆盖视频里的核心反例:2025 年年报(报告期 2025-12-31)在 2026-04 才公告,
2026-01 的回测必须看不到它 —— 按 report_period 对齐就是未来函数。
"""

from __future__ import annotations

import json
import time
from dataclasses import FrozenInstanceError
from pathlib import Path

import pandas as pd
import pytest

from aquant.data.fundamentals import (
    FUNDAMENTAL_FIELDS,
    AnnDateError,
    FinancialRecord,
    FinancialStore,
    FundamentalError,
    fundamentals_as_of,
    pit_financials,
    validate_announcement,
)

OID = "000001.XSHE"


def rec(
    oid: str = OID,
    period: str = "2025-06-30",
    ann: str = "2025-08-28",
    **fields: float | str | None,
) -> FinancialRecord:
    return FinancialRecord(oid=oid, report_period=period, ann_date=ann, fields=fields)


@pytest.fixture()
def store(tmp_path: Path) -> FinancialStore:
    return FinancialStore(tmp_path / "fundamentals")


class TestValidateAnnouncement:
    def test_accepts_supported_date_forms(self) -> None:
        validate_announcement("20250828", 20250630, as_of=pd.Timestamp("2025-09-01"))
        validate_announcement(pd.Timestamp("2025-08-28"), "2025-06-30")
        validate_announcement("2025-08-28 00:00:00", "2025-06-30")

    @pytest.mark.parametrize(
        ("ann", "period"),
        [
            ("2025-06-29", "2025-06-30"),
            (20250629, 20250630),
            ("2024-12-31", "2025-06-30"),
        ],
    )
    def test_ann_before_report_period_raises(self, ann: object, period: object) -> None:
        with pytest.raises(AnnDateError, match="ann_date|公告早于"):
            validate_announcement(ann, period)

    @pytest.mark.parametrize(
        "bad", ["", "2025-13-01", "2025-02-30", "abcdefgh", "202508", "2025082", None]
    )
    def test_malformed_dates_raise(self, bad: object) -> None:
        with pytest.raises(AnnDateError, match="日期非法"):
            validate_announcement(bad, "2025-06-30")
        with pytest.raises(AnnDateError, match="日期非法"):
            validate_announcement("2025-08-28", bad)
        if bad is not None:  # as_of=None 表示"不设上限",不是非法日期
            with pytest.raises(AnnDateError, match="日期非法"):
                validate_announcement("2025-08-28", "2025-06-30", as_of=bad)

    def test_future_ann_with_as_of_raises(self) -> None:
        with pytest.raises(AnnDateError, match="as_of|未来公告"):
            validate_announcement("2026-04-30", "2025-12-31", as_of="2026-01-31")

    def test_future_ann_without_as_of_is_valid(self) -> None:
        assert validate_announcement("2026-04-30", "2025-12-31") is None


class TestFinancialRecord:
    def test_to_from_dict_roundtrip_and_key(self) -> None:
        record = FinancialRecord(
            oid=OID,
            report_period="2025-06-30",
            ann_date="2025-08-28",
            fields={"eps": 1.5, "roe": None, "note": "中文"},
            source="akshare",
            fetched_at="2026-05-01T00:00:00Z",
        )
        payload = json.loads(json.dumps(record.to_dict()))
        assert FinancialRecord.from_dict(payload) == record
        assert record.key == (OID, "2025-06-30", "2025-08-28", "akshare")
        assert set(record.fields) == {"eps", "roe", "note"}

    def test_normalizes_dates_and_copies_fields(self) -> None:
        fields: dict[str, float | str | None] = {"eps": 1.0}
        record = FinancialRecord(OID, 20250630, 20250828, fields)
        fields["eps"] = 9.0
        assert record.report_period == "2025-06-30"
        assert record.ann_date == "2025-08-28"
        assert record.fields == {"eps": 1.0}

    def test_frozen(self) -> None:
        record = rec()
        with pytest.raises(FrozenInstanceError):
            record.oid = "X"  # type: ignore[misc]

    def test_from_dict_rejects_bad_payload(self) -> None:
        with pytest.raises(FundamentalError):
            FinancialRecord.from_dict({"oid": OID, "report_period": "2025-06-30"})
        with pytest.raises(FundamentalError):
            FinancialRecord.from_dict("not a dict")  # type: ignore[arg-type]


class TestStorePIT:
    def test_video_scenario_excludes_future_annual_report(self, store: FinancialStore) -> None:
        assert store.put([
            rec(period="2025-06-30", ann="2025-08-28", eps=0.5),
            rec(period="2025-12-31", ann="2026-04-30", eps=9.9),
        ]) == 2

        # 报告期更早但当时已经公告 → 可用;年报虽已"结束"但未公告 → 不可用
        assert store.as_of(OID, "2026-01-15") == {"eps": 0.5}
        assert store.as_of(OID, "2026-05-01") == {"eps": 9.9}

    def test_latest_ann_date_wins_even_when_report_period_is_older(
        self, store: FinancialStore,
    ) -> None:
        store.put([
            rec(period="2025-12-31", ann="2026-03-01", eps=1.0),
            rec(period="2025-06-30", ann="2026-04-01", eps=2.0),
        ])
        assert store.as_of(OID, "2026-04-02") == {"eps": 2.0}

    def test_tie_break_by_report_period(self, store: FinancialStore) -> None:
        store.put([
            rec(period="2025-03-31", ann="2025-08-30", eps=1.0, roe=0.1),
            rec(period="2025-06-30", ann="2025-08-30", eps=2.0, roe=0.2),
        ])
        assert store.as_of(OID, "2025-09-01") == {"eps": 2.0, "roe": 0.2}

    def test_fields_filter_and_missing_field(self, store: FinancialStore) -> None:
        store.put([
            rec(period="2025-06-30", ann="2025-08-28", eps=1.0),
            rec(period="2025-09-30", ann="2025-10-30", roe=0.2),
        ])
        assert store.as_of(OID, "2025-09-01", fields=["eps"]) == {"eps": 1.0}
        assert store.as_of(OID, "2025-09-01", fields=["eps", "nope"]) == {
            "eps": 1.0,
            "nope": None,
        }
        # 字段是各记录的并集,缺失项以 None 出现,而非 NaN
        assert store.as_of(OID, "2025-09-01") == {"eps": 1.0, "roe": None}

    def test_no_eligible_record(self, store: FinancialStore) -> None:
        assert store.as_of("UNKNOWN", "2026-01-01") is None
        store.put([rec(period="2025-12-31", ann="2026-04-30", eps=1.0)])
        assert store.as_of(OID, "2026-01-01") is None
        with pytest.raises(AnnDateError):
            store.as_of(OID, "not-a-date")

    def test_frame_as_of_one_row_per_oid(self, store: FinancialStore) -> None:
        store.put([
            rec("A", "2025-06-30", "2025-08-30", eps=1.0),
            rec("B", "2025-06-30", "2025-08-30", eps=2.0),
            rec("A", "2025-12-31", "2026-04-30", eps=9.0),
        ])
        frame = store.frame_as_of("2026-01-15")
        assert list(frame.columns) == ["oid", "eps"]
        assert list(frame["oid"]) == ["A", "B"]
        assert frame.loc[frame["oid"] == "A", "eps"].iloc[0] == 1.0
        assert frame.loc[frame["oid"] == "B", "eps"].iloc[0] == 2.0

        selected = store.frame_as_of("2026-05-01", oids=["B", "A", "B"])
        assert list(selected["oid"]) == ["B", "A"]
        assert selected.loc[selected["oid"] == "A", "eps"].iloc[0] == 9.0

    def test_timeline_ordering_and_empty(self, store: FinancialStore) -> None:
        store.put([
            rec(period="2025-12-31", ann="2026-04-30", eps=9.0),
            rec(period="2025-06-30", ann="2025-08-28", eps=1.0),
        ])
        timeline = store.timeline(OID)
        assert list(timeline["ann_date"]) == ["2025-08-28", "2026-04-30"]
        assert list(timeline["report_period"]) == ["2025-06-30", "2025-12-31"]
        assert list(timeline["eps"]) == [1.0, 9.0]
        assert "source" in timeline.columns
        assert store.timeline("UNKNOWN").empty


class TestStoreWrite:
    def test_put_dedupe_keeps_file_unchanged(self, store: FinancialStore) -> None:
        first = rec(period="2025-06-30", ann="2025-08-28", eps=1.0)
        second = rec(period="2025-03-31", ann="2025-08-28", eps=0.8)
        assert store.put([first, second]) == 2

        path = store.root / f"{OID}.parquet"
        mtime, raw = path.stat().st_mtime_ns, path.read_bytes()
        time.sleep(0.01)

        assert store.put([first, second]) == 0
        assert path.stat().st_mtime_ns == mtime
        assert path.read_bytes() == raw
        assert store.put([first, first]) == 0  # 同批重复也只算一条
        assert path.stat().st_mtime_ns == mtime

        time.sleep(0.01)
        third = rec(period="2025-09-30", ann="2025-10-30", eps=3.0)
        assert store.put([third]) == 1
        assert path.stat().st_mtime_ns != mtime
        assert len(pd.read_parquet(path)) == 3

    def test_parquet_schema_is_field_union(self, store: FinancialStore) -> None:
        store.put([
            rec(period="2025-06-30", ann="2025-08-28", eps=1.0, note="甲"),
            rec(period="2025-09-30", ann="2025-10-30", roe=0.2),
        ])
        frame = pd.read_parquet(store.root / f"{OID}.parquet")
        assert set(frame.columns) == {
            "oid", "report_period", "ann_date", "source", "fetched_at",
            "eps", "note", "roe",
        }
        assert set(frame["oid"]) == {OID}

    def test_source_kwarg_and_indexes(self, store: FinancialStore) -> None:
        store.put([rec(oid="A", period="2025-06-30", ann="2025-08-28", eps=1.0)], source="akshare")
        store.put([
            FinancialRecord(
                oid="B", report_period="2025-06-30", ann_date="2025-08-28",
                fields={"eps": 2.0}, source="custom",
            )
        ], source="akshare")
        assert store.sources() == ["akshare", "custom"]
        assert store.oids() == ["A", "B"]

    def test_validates_everything_before_any_write(self, store: FinancialStore) -> None:
        with pytest.raises(AnnDateError):
            store.put([
                rec(period="2025-06-30", ann="2025-08-28", eps=1.0),
                rec(period="2025-06-30", ann="2025-01-01", eps=2.0),
            ])
        assert store.oids() == []
        assert list(store.root.glob("*.parquet")) == []

    def test_field_cannot_shadow_metadata(self, store: FinancialStore) -> None:
        with pytest.raises(FundamentalError, match="元数据列冲突"):
            store.put([rec(period="2025-06-30", ann="2025-08-28", source="hack")])

    def test_default_root_uses_home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        assert FinancialStore().root == tmp_path / "home" / ".aquant" / "fundamentals"


class TestPitFinancials:
    def test_skips_future_announcements(self) -> None:
        records = [
            rec(period="2025-06-30", ann="2025-08-28", eps=1.0),
            rec(period="2025-12-31", ann="2026-04-30", eps=9.9),
            rec("B", "2025-12-31", "2026-04-30", eps=5.0),
        ]
        assert pit_financials(records, "2026-01-15") == {OID: {"eps": 1.0}}
        assert pit_financials(records, "2026-05-01")[OID]["eps"] == 9.9
        assert pit_financials(records, "2025-01-01") == {}

    def test_purity(self) -> None:
        record = rec(period="2025-06-30", ann="2025-08-28", eps=1.0)
        before = record.to_dict()
        result = pit_financials([record], "2025-09-01")
        result[OID]["eps"] = 99.0
        assert record.to_dict() == before
        assert record.fields["eps"] == 1.0

    def test_invalid_record_raises(self) -> None:
        with pytest.raises(AnnDateError):
            pit_financials([rec(period="2025-06-30", ann="2025-01-01", eps=1.0)], "2026-01-01")


class TestFundamentalsAsOfHelper:
    def test_with_store(self, store: FinancialStore) -> None:
        store.put([
            rec("A", "2025-06-30", "2025-08-30", eps=1.0, roe=0.1),
            rec("A", "2025-12-31", "2026-04-30", eps=9.0, roe=0.9),
        ])
        assert fundamentals_as_of(store, "2026-01-01", oid="A") == {"eps": 1.0, "roe": 0.1}
        assert fundamentals_as_of(store, "2026-01-01", oid="A", fields=["eps"]) == {"eps": 1.0}
        assert fundamentals_as_of(store, "2026-01-01", oid="Z") is None
        assert fundamentals_as_of(store, "2026-05-01") == {"A": {"eps": 9.0, "roe": 0.9}}

    def test_with_records(self) -> None:
        records = [
            rec("A", "2025-06-30", "2025-08-30", eps=1.0, roe=0.1),
            rec("A", "2025-12-31", "2026-04-30", eps=9.0, roe=0.9),
        ]
        assert fundamentals_as_of(records, "2026-01-01", oid="A", fields=["roe"]) == {"roe": 0.1}
        assert fundamentals_as_of(records, "2026-01-01", oid="Z") is None
        assert fundamentals_as_of(records, "2026-05-01") == {"A": {"eps": 9.0, "roe": 0.9}}


def test_fundamental_fields_constant() -> None:
    assert set(FUNDAMENTAL_FIELDS) == {
        "eps", "roe", "revenue", "net_profit", "total_assets",
        "total_liabilities", "operating_cash_flow",
    }
