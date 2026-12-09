"""Layer 2:只追加、内容寻址的**原始层**归档(与加工层缓存严格分离)。

设计纪律(见视频/设计文档 ADR):
- 原始层:拉下来什么样就存什么样,一个字不改;只写一次,永不 upsert / 裁剪 /
  LRU 淘汰;出问题可以拿原始字节回去对账。
- 加工层:清洗、复权、对齐之后的结果(ParquetCache / DuckDBCache 等),允许变更。
- 内容寻址:文件名就是 payload 字节的 sha256,天然按内容去重;同一份字节重复
  拉取不会产生第二份文件,也不会触碰已有文件(包括 mtime / 权限位)。
- 写入即置只读(0o444):从文件系统层面阻止"顺手改一行"的误操作。

落盘布局::

    <root>/<safe_source>/<safe_kind>/<sha256>.<parquet|json>   # 原始字节
    <root>/<safe_source>/<safe_kind>/<sha256>.meta.json        # 索引元数据

``archive_source`` 把一个 BarSource 包成"透明归档代理":每个协议方法调用底层
一次,把**原样返回对象**归档后原样交回,不做任何拷贝/转换/过滤。
"""

from __future__ import annotations

import hashlib
import json
import re
from ast import literal_eval
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from aquant.data.provider import BarSource

__all__ = [
    "RawRecord",
    "RawStoreError",
    "RawStore",
    "ArchivedSource",
    "archive_source",
    "replay",
]


class RawStoreError(Exception):
    """原始层归档异常:元数据冲突、文件缺失、校验和不一致、序列化失败等。"""


@dataclass
class RawRecord:
    """一条不可变归档记录的索引(真正的内容在 ``path`` 指向的文件里)。"""

    source: str
    kind: str
    oid: str
    sha256: str
    path: str
    size: int
    fetched_at: str
    params: dict
    content_type: str

    def to_dict(self) -> dict:
        """转成可 JSON 序列化的普通 dict(即 sidecar meta 的内容)。"""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RawRecord:
        """从 sidecar meta 还原记录;缺字段/类型不对时抛 RawStoreError。"""
        try:
            return cls(
                source=str(data["source"]),
                kind=str(data["kind"]),
                oid=str(data["oid"]),
                sha256=str(data["sha256"]),
                path=str(data["path"]),
                size=int(data["size"]),
                fetched_at=str(data["fetched_at"]),
                params=dict(data.get("params") or {}),
                content_type=str(data.get("content_type") or "json"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RawStoreError(f"RawRecord 元数据字段损坏: {exc}") from exc


_META_SUFFIX = ".meta.json"
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")

# parquet schema metadata 里的小标记:区分 DataFrame / Series 并还原 Series.name
# 和 DatetimeIndex.freq(这两项 pandas 元数据不会自己完整保留)。
_META_KIND = b"aquant_raw_kind"
_META_KIND_SERIES = b"series"
_META_SERIES_NAME = b"aquant_raw_series_name"
_META_INDEX_FREQ = b"aquant_raw_index_freq"

_MISSING = object()


def _safe(name: str) -> str:
    """把来源/方法名收敛成安全、稳定、可读的目录名(与 duckdb_cache 口径一致)。"""
    cleaned = _UNSAFE.sub("_", str(name))[:120]
    if cleaned in ("", ".", ".."):
        cleaned = "empty" if not cleaned else f"_{cleaned}"
    return cleaned


def _canonical_params(params: dict | None) -> str:
    """参数规范化:键顺序无关,用于 dedupe 冲突检测和 find 的精确匹配。"""
    try:
        return json.dumps(params or {}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise RawStoreError(f"params 无法规范化: {exc}") from exc


def _index_freq(index: pd.Index) -> str | None:
    freq = getattr(index, "freq", None)
    return getattr(freq, "freqstr", None) if freq is not None else None


def _restore_index_freq(frame: pd.DataFrame | pd.Series, freq: str | None) -> None:
    if freq and isinstance(frame.index, pd.DatetimeIndex):
        from pandas.tseries.frequencies import to_offset

        frame.index.freq = to_offset(freq)


def _serialize(payload: Any) -> tuple[bytes, str]:
    """确定性序列化:表格 → parquet,其余 JSON 值 → 排序后的 utf-8 JSON。"""
    if isinstance(payload, (pd.DataFrame, pd.Series)):
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError as exc:  # pragma: no cover - 环境缺依赖时才有
            raise RawStoreError("归档 DataFrame/Series 需要 pyarrow") from exc
        try:
            if isinstance(payload, pd.Series):
                # to_frame() 保留索引与 name;name 额外写进 schema metadata,
                # 这样无 name 的 Series 也能精确还原(None 不会变成列号 0)。
                table = pa.Table.from_pandas(payload.to_frame(), preserve_index=True)
                extra = {
                    _META_KIND: _META_KIND_SERIES,
                    _META_SERIES_NAME: repr(payload.name).encode("utf-8"),
                }
            else:
                table = pa.Table.from_pandas(payload, preserve_index=True)
                extra = {}
            freq = _index_freq(payload.index)
            if freq is not None:
                extra[_META_INDEX_FREQ] = freq.encode("ascii")
            metadata = dict(table.schema.metadata or {})
            metadata.update(extra)
            table = table.replace_schema_metadata(metadata)
            sink = pa.BufferOutputStream()
            pq.write_table(table, sink)
            return sink.getvalue().to_pybytes(), "parquet"
        except RawStoreError:
            raise
        except Exception as exc:
            raise RawStoreError(f"payload 无法序列化为 parquet: {exc}") from exc

    try:
        text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise RawStoreError(f"payload 无法序列化为 JSON: {exc}") from exc
    return text.encode("utf-8"), "json"


def _deserialize(data: bytes, content_type: str) -> Any:
    """``_serialize`` 的逆操作;只负责还原,不改值。"""
    if content_type == "parquet":
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError as exc:  # pragma: no cover
            raise RawStoreError("读取 parquet 归档需要 pyarrow") from exc
        try:
            table = pq.read_table(pa.BufferReader(data))
            metadata = table.schema.metadata or {}
            frame = table.to_pandas()
            _restore_index_freq(frame, metadata.get(_META_INDEX_FREQ, b"").decode("ascii") or None)
            if metadata.get(_META_KIND) == _META_KIND_SERIES:
                if frame.shape[1] != 1:
                    raise RawStoreError("Series 归档列数不是 1")
                series = frame.iloc[:, 0]
                raw_name = metadata.get(_META_SERIES_NAME, b"None").decode("utf-8")
                try:
                    series.name = literal_eval(raw_name)
                except (ValueError, SyntaxError, TypeError):
                    series.name = raw_name
                return series
            return frame
        except RawStoreError:
            raise
        except Exception as exc:
            raise RawStoreError(f"parquet 归档反序列化失败: {exc}") from exc
    if content_type == "json":
        try:
            return json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RawStoreError(f"JSON 归档反序列化失败: {exc}") from exc
    raise RawStoreError(f"未知归档 content_type: {content_type!r}")


def _fetched_key(record: RawRecord) -> str:
    return record.fetched_at


class RawStore:
    """只追加的内容寻址原始归档。支持按 sha / 元数据精确定位与对账校验。"""

    def __init__(self, root: str | Path | None = None) -> None:
        # 延迟计算默认根目录:测试进程会在导入后改 HOME,这里每次实例化都重新读。
        self.root = (
            Path(root).expanduser()
            if root is not None
            else Path.home() / ".aquant" / "cache" / "raw"
        )
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # 内部:路径 / 元数据
    # ------------------------------------------------------------------
    def _dir(self, source: str, kind: str) -> Path:
        return self.root / _safe(source) / _safe(kind)

    @staticmethod
    def _meta_path(data_path: Path) -> Path:
        return data_path.with_name(f"{data_path.stem}{_META_SUFFIX}")

    @staticmethod
    def _read_meta(meta_path: Path) -> RawRecord:
        try:
            with open(meta_path, "r", encoding="utf-8") as fh:
                return RawRecord.from_dict(json.load(fh))
        except RawStoreError:
            raise
        except (OSError, ValueError, TypeError) as exc:
            raise RawStoreError(f"归档元数据不可读: {meta_path}: {exc}") from exc

    def _existing_record(
        self, data_path: Path, meta_path: Path, source: str, kind: str, oid: str,
        params: dict, sha256: str, content_type: str, size: int,
    ) -> RawRecord:
        """命中已有内容:只读比对元数据,绝不写/改任何文件。"""
        if not meta_path.exists():
            raise RawStoreError(f"归档不完整(有数据无元数据): {data_path}")
        record = self._read_meta(meta_path)
        actual = (
            record.source, record.kind, record.oid, _canonical_params(record.params),
            record.sha256, record.content_type, record.size,
        )
        expected = (
            source, kind, oid, _canonical_params(params), sha256, content_type, size,
        )
        if actual != expected:
            raise RawStoreError(
                f"sha256 冲突: {sha256} 已归档元数据与本次 put 不一致 "
                f"(现有={actual[:4]}, 本次={expected[:4]})"
            )
        return record

    def _find_file(
        self, sha256: str, *, source: str | None = None, kind: str | None = None,
    ) -> Path:
        """按 sha 找数据文件;带 source/kind 时优先限定目录,再全局回退。"""
        sha256 = sha256.split(_META_SUFFIX)[0]
        for suffix in (".parquet", ".json"):
            if source is not None and kind is not None:
                candidate = self._dir(source, kind) / f"{sha256}{suffix}"
                if candidate.exists():
                    return candidate
        dirs: list[Path]
        if source is not None and kind is not None:
            dirs = [self._dir(source, kind), self.root]
        elif source is not None:
            dirs = [self.root / _safe(source), self.root]
        else:
            dirs = [self.root]
        seen: set[Path] = set()
        for directory in dirs:
            if not directory.exists():
                continue
            for suffix in (".parquet", ".json"):
                candidate = directory / f"{sha256}{suffix}"
                if candidate.exists() and candidate not in seen:
                    return candidate
            for candidate in sorted(directory.rglob(f"{sha256}.*")):
                if candidate.name.endswith(_META_SUFFIX) or candidate in seen:
                    continue
                if candidate.suffix in (".parquet", ".json"):
                    return candidate
                seen.add(candidate)
        raise RawStoreError(f"原始记录不存在: sha256={sha256}")

    def _resolve(
        self, record_or_sha: RawRecord | str, *, source: str | None = None,
        kind: str | None = None,
    ) -> tuple[RawRecord, Path]:
        if isinstance(record_or_sha, RawRecord):
            record = record_or_sha
            if source is not None and str(source) != record.source:
                raise RawStoreError(f"source 不匹配: {source} != {record.source}")
            if kind is not None and str(kind) != record.kind:
                raise RawStoreError(f"kind 不匹配: {kind} != {record.kind}")
            path = Path(record.path)
            if not path.exists():
                path = self._find_file(record.sha256, source=record.source, kind=record.kind)
            return record, path

        sha256 = str(record_or_sha).split(_META_SUFFIX)[0]
        for suffix in (".parquet", ".json"):
            if sha256.endswith(suffix):
                sha256 = sha256[: -len(suffix)]
                break
        path = self._find_file(sha256, source=source, kind=kind)
        meta_path = self._meta_path(path)
        if not meta_path.exists():
            raise RawStoreError(f"原始记录缺少元数据: {meta_path}")
        record = self._read_meta(meta_path)
        if record.sha256 != sha256:
            raise RawStoreError(f"元数据 sha256 不匹配: {record.sha256} != {sha256}")
        if source is not None and str(source) != record.source:
            raise RawStoreError(f"source 不匹配: {source} != {record.source}")
        if kind is not None and str(kind) != record.kind:
            raise RawStoreError(f"kind 不匹配: {kind} != {record.kind}")
        return record, path

    # ------------------------------------------------------------------
    # 公开 API
    # ------------------------------------------------------------------
    def put(
        self, source: str, kind: str, oid: str, payload: Any, *, params: dict | None = None,
    ) -> RawRecord:
        """原样归档 payload;内容相同则直接返回既有记录(不写盘、不碰 mtime)。"""
        source, kind, oid = str(source), str(kind), str(oid)
        params = dict(params or {})
        _canonical_params(params)  # 提前拒绝不可 JSON 化的 params
        data, content_type = _serialize(payload)
        # 内容寻址必须把 source/kind/oid 纳入摘要:不同标的的空表(如 dividends)字节
        # 完全相同,若只按 payload 哈希会互相冲突,导致数据管理操作 500。
        header = f"{source}\0{kind}\0{oid}\0".encode("utf-8")
        sha256 = hashlib.sha256(header + data).hexdigest()
        size = len(data)

        directory = self._dir(source, kind)
        data_path = directory / f"{sha256}.{content_type}"
        meta_path = self._meta_path(data_path)

        if data_path.exists() or meta_path.exists():
            return self._existing_record(
                data_path, meta_path, source, kind, oid, params,
                sha256, content_type, size,
            )

        directory.mkdir(parents=True, exist_ok=True)
        try:
            with open(data_path, "xb") as fh:
                fh.write(data)
        except FileExistsError:
            # 并发 put:另一个进程刚写入同样内容,按既有记录处理(不覆盖)。
            return self._existing_record(
                data_path, meta_path, source, kind, oid, params,
                sha256, content_type, size,
            )
        data_path.chmod(0o444)  # 原始字节只读:从权限层面保证 append-only

        record = RawRecord(
            source=source,
            kind=kind,
            oid=oid,
            sha256=sha256,
            path=str(data_path),
            size=size,
            fetched_at=datetime.now(timezone.utc).isoformat(),
            params=params,
            content_type=content_type,
        )
        try:
            with open(meta_path, "x", encoding="utf-8") as fh:
                json.dump(record.to_dict(), fh, sort_keys=True, ensure_ascii=False)
        except Exception as exc:
            raise RawStoreError(f"写入归档元数据失败: {meta_path}: {exc}") from exc
        return record

    def get(
        self, record_or_sha: RawRecord | str, *, source: str | None = None,
        kind: str | None = None,
    ) -> Any:
        """读取并**校验**原始 payload;任何缺失/篡改都抛 RawStoreError。"""
        record, path = self._resolve(record_or_sha, source=source, kind=kind)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise RawStoreError(f"原始记录不可读: {path}: {exc}") from exc
        if len(data) != record.size:
            raise RawStoreError(f"归档大小不匹配: {path}: {len(data)} != {record.size}")
        header = f"{record.source}\0{record.kind}\0{record.oid}\0".encode("utf-8")
        if hashlib.sha256(header + data).hexdigest() != record.sha256:
            raise RawStoreError(f"归档校验和不匹配(已被修改): {path}")
        content_type = path.suffix.lstrip(".") or record.content_type
        return _deserialize(data, content_type)

    def find(
        self, source: str, kind: str, oid: str, params: dict | None = None,
    ) -> RawRecord | None:
        """按 source/kind/oid + params 子集精确查找,返回 fetched_at 最新的一条。"""
        directory = self._dir(source, kind)
        if not directory.exists():
            return None
        matches: list[RawRecord] = []
        for meta_path in directory.glob(f"*{_META_SUFFIX}"):
            record = self._read_meta(meta_path)
            if record.source != str(source) or record.kind != str(kind) or record.oid != str(oid):
                continue
            if params is not None and any(
                record.params.get(key, _MISSING) != value for key, value in params.items()
            ):
                continue
            matches.append(record)
        if not matches:
            return None
        return max(matches, key=_fetched_key)

    def list(
        self, source: str | None = None, kind: str | None = None,
        oid: str | None = None,
    ) -> list[RawRecord]:
        """列出归档记录(可按 source/kind/oid 过滤),按 fetched_at 升序。"""
        records: list[RawRecord] = []
        for meta_path in self.root.rglob(f"*{_META_SUFFIX}"):
            record = self._read_meta(meta_path)
            if source is not None and record.source != str(source):
                continue
            if kind is not None and record.kind != str(kind):
                continue
            if oid is not None and record.oid != str(oid):
                continue
            records.append(record)
        records.sort(key=_fetched_key)
        return records

    def verify(self, record: RawRecord) -> bool:
        """对账用:校验文件当前字节是否仍等于归档时的 sha256/size。"""
        try:
            path = Path(record.path)
            if not path.exists():
                path = self._find_file(record.sha256, source=record.source, kind=record.kind)
            data = path.read_bytes()
        except (OSError, RawStoreError, TypeError, ValueError):
            return False
        header = f"{record.source}\0{record.kind}\0{record.oid}\0".encode("utf-8")
        return (len(data) == record.size
                and hashlib.sha256(header + data).hexdigest() == record.sha256)

    def stats(self) -> dict:
        """归档规模统计:记录总数 / 按 kind 计数 / 原始字节总量。"""
        by_kind: dict[str, int] = {}
        total = 0
        total_bytes = 0
        for meta_path in self.root.rglob(f"*{_META_SUFFIX}"):
            record = self._read_meta(meta_path)
            by_kind[record.kind] = by_kind.get(record.kind, 0) + 1
            total += 1
            total_bytes += record.size
        return {"count": total, "by_kind": by_kind, "total_bytes": total_bytes}


class ArchivedSource:
    """BarSource 透明归档代理:底层调用一次,原样归档,原样返回。"""

    def __init__(self, source: BarSource, store: RawStore, name: str) -> None:
        self._source = source
        self.raw_store = store
        self.raw_name = name
        self.raw_records: list[RawRecord] = []
        # 可选能力:只在底层确实有该能力时委托,用 wraps 保留可内省性。
        for attr in ("close", "stats"):
            target = getattr(source, attr, None)
            if callable(target):

                @wraps(target)
                def _delegated(*args: Any, _target: Any = target, **kwargs: Any) -> Any:
                    return _target(*args, **kwargs)

                setattr(self, attr, _delegated)

    @property
    def source(self) -> BarSource:
        """被归档的底层 source(测试/调试用)。"""
        return self._source

    def _archive(self, kind: str, oid: str, payload: Any, params: dict | None) -> Any:
        record = self.raw_store.put(self.raw_name, kind, oid, payload, params=params)
        self.raw_records.append(record)
        return payload

    # BarSource 协议:显式实现,保证 isinstance(wrapper, BarSource) 成立。
    def instruments(self) -> list[dict]:
        payload = self._source.instruments()
        return self._archive("instruments", "", payload, {})

    def daily_raw(self, oid: str) -> pd.DataFrame:
        payload = self._source.daily_raw(oid)
        return self._archive("daily_raw", oid, payload, {"oid": oid})

    def adjust_factor(self, oid: str) -> pd.Series:
        payload = self._source.adjust_factor(oid)
        return self._archive("adjust_factor", oid, payload, {"oid": oid})

    def dividends(self, oid: str) -> pd.DataFrame:
        payload = self._source.dividends(oid)
        return self._archive("dividends", oid, payload, {"oid": oid})

    def splits(self, oid: str) -> pd.DataFrame:
        payload = self._source.splits(oid)
        return self._archive("splits", oid, payload, {"oid": oid})

    def suspended_days(self, oid: str) -> list[int]:
        payload = self._source.suspended_days(oid)
        return self._archive("suspended_days", oid, payload, {"oid": oid})

    def st_days(self, oid: str) -> list[int]:
        payload = self._source.st_days(oid)
        return self._archive("st_days", oid, payload, {"oid": oid})


def archive_source(
    source: BarSource, store: RawStore | None = None, *, name: str | None = None,
) -> ArchivedSource:
    """把 source 包成原始层归档代理;不传 store 时使用默认 ``~/.aquant/cache/raw``。"""
    if store is None:
        store = RawStore()
    raw_name = name or str(getattr(source, "name", None) or type(source).__name__)
    return ArchivedSource(source, store, raw_name)


def replay(record: RawRecord, store: RawStore | None = None) -> Any:
    """对账:从原始层取回一条记录(不经过任何加工层缓存)。"""
    if store is None:
        store = RawStore()
    return store.get(record)
