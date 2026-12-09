"""原始层(append-only 内容寻址归档)测试:保真往返、不可变、去重、篡改检测、透明代理。

全程 offline:数据源是本地假对象,归档写在 pytest 的 tmp_path 下。
"""

from __future__ import annotations

import json
import stat
import time
from collections import Counter
from pathlib import Path

import pandas as pd
import pytest

from aquant.data.provider import DAILY_COLUMNS, BarSource
from aquant.data.raw_store import (
    RawRecord,
    RawStore,
    RawStoreError,
    archive_source,
    replay,
)


class FakeSource:
    """最小 BarSource 假实现:每个方法返回固定对象并记录调用次数。"""

    name = "fake"

    def __init__(self) -> None:
        index = pd.DatetimeIndex(["2024-01-02", "2024-01-03"], name="date")
        self.daily = pd.DataFrame(
            {col: [1.0 + i, 2.0 + i] for i, col in enumerate(DAILY_COLUMNS)},
            index=index,
        )
        self.factor = pd.Series([1.0, 1.1], index=index, name="adjust_factor")
        self.dividend_rows = pd.DataFrame(
            {"ex_date": [20240103], "dividend_cash_before_tax": [0.5]}
        )
        self.split_rows = pd.DataFrame({"ex_date": [20240103], "split_factor": [2.0]})
        self.instrument_rows = [
            {"order_book_id": "000001.XSHE", "symbol": "平安银行", "round_lot": 100}
        ]
        self.suspended_list = [20240102]
        self.st_list: list[int] = []
        self.calls: Counter[str] = Counter()

    def instruments(self) -> list[dict]:
        self.calls["instruments"] += 1
        return self.instrument_rows

    def daily_raw(self, oid: str) -> pd.DataFrame:
        self.calls["daily_raw"] += 1
        return self.daily

    def adjust_factor(self, oid: str) -> pd.Series:
        self.calls["adjust_factor"] += 1
        return self.factor

    def dividends(self, oid: str) -> pd.DataFrame:
        self.calls["dividends"] += 1
        return self.dividend_rows

    def splits(self, oid: str) -> pd.DataFrame:
        self.calls["splits"] += 1
        return self.split_rows

    def suspended_days(self, oid: str) -> list[int]:
        self.calls["suspended_days"] += 1
        return self.suspended_list

    def st_days(self, oid: str) -> list[int]:
        self.calls["st_days"] += 1
        return self.st_list


class ClosableSource(FakeSource):
    """带可选能力(close/stats)的 source,用于验证委托。"""

    def close(self) -> str:
        self.calls["close"] += 1
        return "closed"

    def stats(self) -> dict:
        self.calls["stats"] += 1
        return {"source": "fake"}


@pytest.fixture()
def store(tmp_path: Path) -> RawStore:
    return RawStore(tmp_path / "raw")


class TestRawRecord:
    def test_to_from_dict(self) -> None:
        record = RawRecord(
            source="ak", kind="daily_raw", oid="000001.XSHE", sha256="a" * 64,
            path="/tmp/a.parquet", size=12, fetched_at="2026-01-01T00:00:00+00:00",
            params={"oid": "000001.XSHE"}, content_type="parquet",
        )
        restored = RawRecord.from_dict(json.loads(json.dumps(record.to_dict())))
        assert restored == record


class TestRawStoreRoundtrip:
    def test_dataframe_parquet_exact(self, store: RawStore, tmp_path: Path) -> None:
        index = pd.DatetimeIndex(["2024-01-02", "2024-01-03"], name="date")
        df = pd.DataFrame(
            {col: [1.5, 2.5] for col in DAILY_COLUMNS}, index=index
        )
        record = store.put("ak", "daily_raw", "000001.XSHE", df, params={"oid": "000001.XSHE"})

        assert record.source == "ak"
        assert record.kind == "daily_raw"
        assert record.oid == "000001.XSHE"
        assert record.content_type == "parquet"
        assert record.size > 0
        assert len(record.sha256) == 64
        assert record.params == {"oid": "000001.XSHE"}
        assert record.fetched_at.endswith("+00:00")
        assert Path(record.path) == tmp_path / "raw" / "ak" / "daily_raw" / f"{record.sha256}.parquet"
        assert stat.S_IMODE(Path(record.path).stat().st_mode) == 0o444

        pd.testing.assert_frame_equal(store.get(record), df)
        assert store.verify(record) is True

    def test_series_parquet_exact_named_and_unnamed(self, store: RawStore) -> None:
        index = pd.DatetimeIndex(["2024-01-02", "2024-01-03"], name="date")
        named = pd.Series([1.0, 1.1], index=index, name="adjust_factor")
        unnamed = pd.Series([2.0, 2.2], index=index)

        rec_named = store.put("ak", "adjust_factor", "000001.XSHE", named)
        rec_unnamed = store.put("ak", "adjust_factor", "000001.XSHE", unnamed)

        returned = store.get(rec_named)
        assert isinstance(returned, pd.Series)
        pd.testing.assert_series_equal(returned, named)
        pd.testing.assert_series_equal(store.get(rec_unnamed), unnamed)

    def test_dataframe_with_freq_roundtrips_exactly(self, store: RawStore) -> None:
        index = pd.date_range("2024-01-02", periods=3, freq="D", name="date")
        df = pd.DataFrame({"close": [1.0, 2.0, 3.0]}, index=index)
        pd.testing.assert_frame_equal(store.get(store.put("s", "k", "o", df)), df)

    def test_dict_and_list_json_exact(self, store: RawStore) -> None:
        payload = {"乙": [1, 2], "甲": {"b": True, "a": None}, "s": "中文"}
        days = [20240102, 20240103]
        rec_dict = store.put("ak", "instruments", "", payload)
        rec_list = store.put("ak", "suspended_days", "000001.XSHE", days)

        assert rec_dict.content_type == rec_list.content_type == "json"
        assert store.get(rec_dict) == payload
        assert store.get(rec_list) == days
        raw = Path(rec_dict.path).read_bytes()
        assert "乙".encode("utf-8") in raw, "ensure_ascii=False:中文必须原样落盘"
        assert raw == json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8"), "sort_keys=True:键必须确定性排序"

    def test_scalar_json_roundtrip(self, store: RawStore) -> None:
        assert store.get(store.put("s", "k", "o", 42)) == 42
        assert store.get(store.put("s", "k", "o", "原始字节")) == "原始字节"

    def test_get_by_sha_and_hints(self, store: RawStore) -> None:
        rec = store.put("ak", "daily_raw", "X", {"v": 1})
        assert store.get(rec.sha256) == {"v": 1}
        assert store.get(f"{rec.sha256}.json", source="ak", kind="daily_raw") == {"v": 1}
        with pytest.raises(RawStoreError, match="source 不匹配"):
            store.get(rec.sha256, source="wrong")
        with pytest.raises(RawStoreError, match="kind 不匹配"):
            store.get(rec, kind="wrong")

    def test_get_missing_raises(self, store: RawStore) -> None:
        with pytest.raises(RawStoreError):
            store.get("f" * 64)


class TestRawStoreImmutability:
    def test_dedupe_same_path_same_mtime(self, store: RawStore, tmp_path: Path) -> None:
        df = pd.DataFrame({"close": [1.0, 2.0]}, index=pd.DatetimeIndex(["2024-01-02", "2024-01-03"]))
        first = store.put("ak", "daily_raw", "X", df, params={"a": 1, "b": 2})
        data_path = Path(first.path)
        meta_path = data_path.with_name(f"{data_path.stem}.meta.json")
        data_mtime, meta_mtime = data_path.stat().st_mtime_ns, meta_path.stat().st_mtime_ns
        data_bytes, meta_bytes = data_path.read_bytes(), meta_path.read_bytes()

        # 相同内容 + 键顺序不同的等价 params:不写盘、不碰 mtime、不改权限位
        second = store.put("ak", "daily_raw", "X", df, params={"b": 2, "a": 1})
        assert second.path == first.path
        assert second.sha256 == first.sha256
        assert second.fetched_at == first.fetched_at
        assert data_path.stat().st_mtime_ns == data_mtime
        assert meta_path.stat().st_mtime_ns == meta_mtime
        assert data_path.read_bytes() == data_bytes
        assert meta_path.read_bytes() == meta_bytes
        assert stat.S_IMODE(data_path.stat().st_mode) == 0o444
        assert len(store.list()) == 1

    def test_conflicting_params_raises_without_touching_files(self, store: RawStore) -> None:
        first = store.put("ak", "daily_raw", "X", {"v": 1}, params={"seed": 1})
        data_path = Path(first.path)
        meta_path = data_path.with_name(f"{data_path.stem}.meta.json")
        before = (data_path.read_bytes(), meta_path.read_bytes(), data_path.stat().st_mtime_ns)

        with pytest.raises(RawStoreError, match="sha256 冲突"):
            store.put("ak", "daily_raw", "X", {"v": 1}, params={"seed": 2})
        # 不同 oid 的空表字节相同,但摘要含 oid,应各自独立归档(不会误报冲突)
        second = store.put("ak", "daily_raw", "Y", {"v": 1}, params={"seed": 1})
        assert second.sha256 != first.sha256
        assert len(store.list()) == 2

        # 元数据被外部改写(如换了 oid)也要识别为冲突,且不得覆盖
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["oid"] = "tampered"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        with pytest.raises(RawStoreError, match="sha256 冲突"):
            store.put("ak", "daily_raw", "X", {"v": 1}, params={"seed": 1})
        assert data_path.read_bytes() == before[0]
        assert data_path.stat().st_mtime_ns == before[2]

    def test_tampered_file_fails_verify_and_get(self, store: RawStore) -> None:
        record = store.put("ak", "suspended_days", "X", [20240102])
        path = Path(record.path)
        path.chmod(0o644)
        path.write_bytes(path.read_bytes().replace(b"2]", b"3]"))  # 等长篡改:先撞校验和,而不是长度检查
        assert store.verify(record) is False
        with pytest.raises(RawStoreError, match="校验和"):
            store.get(record)

    def test_truncated_file_raises(self, store: RawStore) -> None:
        record = store.put("ak", "instruments", "", {"a": 1})
        path = Path(record.path)
        path.chmod(0o644)
        path.write_bytes(b"{}")
        with pytest.raises(RawStoreError, match="大小不匹配"):
            store.get(record)


class TestRawStoreIndex:
    def test_find_by_params_subset_newest_first(self, store: RawStore) -> None:
        old = store.put("ak", "daily_raw", "X", {"v": 1}, params={"start": "2024-01-01", "seed": 1})
        time.sleep(0.01)
        new = store.put("ak", "daily_raw", "X", {"v": 2}, params={"start": "2024-01-02", "seed": 2})

        assert store.find("ak", "daily_raw", "X") == new
        assert store.find("ak", "daily_raw", "X", {"start": "2024-01-01"}) == old
        assert store.find("ak", "daily_raw", "X", {"seed": 2}) == new
        assert store.find("ak", "daily_raw", "X", {"start": "2024-01-01", "seed": 1}) == old
        assert store.find("ak", "daily_raw", "X", {"seed": 99}) is None
        assert store.find("ak", "daily_raw", "Y") is None
        assert store.find("ak", "nonexistent", "X") is None

    def test_list_filters_and_sorting(self, store: RawStore) -> None:
        a1 = store.put("ak", "daily_raw", "X", {"v": 1})
        time.sleep(0.01)
        b1 = store.put("baostock", "daily_raw", "X", {"v": 2})
        time.sleep(0.01)
        a2 = store.put("ak", "instruments", "", {"v": 3})

        assert store.list() == [a1, b1, a2]
        assert store.list(source="ak") == [a1, a2]
        assert store.list(kind="daily_raw") == [a1, b1]
        assert store.list(oid="X") == [a1, b1]
        assert store.list(source="ak", kind="instruments") == [a2]
        assert store.list(source="nope") == []

    def test_stats(self, store: RawStore) -> None:
        r1 = store.put("ak", "daily_raw", "X", {"v": 1})
        r2 = store.put("ak", "daily_raw", "Y", {"v": 2})
        r3 = store.put("ak", "instruments", "", {"v": 3})
        stats = store.stats()
        assert stats["count"] == 3
        assert stats["by_kind"] == {"daily_raw": 2, "instruments": 1}
        assert stats["total_bytes"] == r1.size + r2.size + r3.size
        assert store.stats() == stats

    def test_default_root_uses_home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        assert RawStore().root == tmp_path / "home" / ".aquant" / "cache" / "raw"


class TestArchiveSource:
    def test_wraps_every_method_and_archives_exact_payloads(
        self, store: RawStore,
    ) -> None:
        source = FakeSource()
        wrapped = archive_source(source, store, name="fake")
        assert wrapped.raw_store is store
        assert wrapped.raw_name == "fake"
        assert wrapped.raw_records == []
        assert isinstance(wrapped, BarSource)
        assert isinstance(wrapped, FakeSource) is False

        oid = "000001.XSHE"
        assert wrapped.instruments() is source.instrument_rows
        assert wrapped.daily_raw(oid) is source.daily
        assert wrapped.adjust_factor(oid) is source.factor
        assert wrapped.dividends(oid) is source.dividend_rows
        assert wrapped.splits(oid) is source.split_rows
        assert wrapped.suspended_days(oid) is source.suspended_list
        assert wrapped.st_days(oid) is source.st_list

        # 每个协议方法恰好回源一次
        expected_calls = {
            "instruments": 1, "daily_raw": 1, "adjust_factor": 1,
            "dividends": 1, "splits": 1, "suspended_days": 1, "st_days": 1,
        }
        assert dict(source.calls) == expected_calls

        records = wrapped.raw_records
        assert [r.kind for r in records] == [
            "instruments", "daily_raw", "adjust_factor",
            "dividends", "splits", "suspended_days", "st_days",
        ]
        assert all(r.source == "fake" for r in records)
        assert all(r.params == {"oid": oid} for r in records[1:])
        assert records[0].params == {}
        assert records[0].oid == ""

        # 归档内容与底层返回逐项一致(其中 Series/DataFrame 无 freq 元数据差异)
        pd.testing.assert_frame_equal(store.get(records[1]), source.daily)
        pd.testing.assert_series_equal(store.get(records[2]), source.factor)
        pd.testing.assert_frame_equal(store.get(records[3]), source.dividend_rows)
        pd.testing.assert_frame_equal(store.get(records[4]), source.split_rows)
        assert store.get(records[0]) == source.instrument_rows
        assert store.get(records[5]) == source.suspended_list
        assert store.get(records[6]) == source.st_list
        assert store.stats()["count"] == 7

    def test_repeated_call_fetches_again_but_dedupes_archive(self, store: RawStore) -> None:
        source = FakeSource()
        wrapped = archive_source(source, store)
        first = wrapped.daily_raw("X")
        second = wrapped.daily_raw("X")
        assert first is second is source.daily
        assert source.calls["daily_raw"] == 2
        assert len(wrapped.raw_records) == 2
        assert wrapped.raw_records[0].sha256 == wrapped.raw_records[1].sha256
        assert store.stats()["count"] == 1  # 同名同字节不产生第二份归档

    def test_optional_capabilities_are_delegated_only_when_present(
        self, store: RawStore,
    ) -> None:
        plain = archive_source(FakeSource(), store)
        assert not hasattr(plain, "close")
        assert not hasattr(plain, "stats")

        closable = ClosableSource()
        wrapped = archive_source(closable, store)
        assert wrapped.close() == "closed"
        assert wrapped.stats() == {"source": "fake"}
        assert closable.calls["close"] == 1
        assert closable.calls["stats"] == 1

    def test_replay_reads_same_bytes(self, store: RawStore) -> None:
        source = FakeSource()
        wrapped = archive_source(source, store, name="fake")
        wrapped.instruments()
        assert replay(wrapped.raw_records[0], store) == source.instrument_rows
