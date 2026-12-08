"""财务基本面数据的 PIT(point-in-time)存储:一切按**公告日**对齐,不按报告期。

视频里的纪律:"2025 年年报报告期是 12 月 31 号,公告日可能是 2026 年 4 月,
你在 1 月就用上它,那就是未来函数。财务数据按公告日对齐,这是纪律,不是优化。"
FRED 允许按"当时能拿到的版本"取数 —— 本模块把同一原则落到 A 股财务数据上:

- 一条 :class:`FinancialRecord` 同时记录 ``report_period``(报告期结束日)和
  ``ann_date``(公告日)。**只有 ann_date <= 回测日**的记录才是当时可知的;
- 存储层把每个 oid 写成一个**不可变** parquet 文件。重复 put 相同 key
  ``(oid, report_period, ann_date, source)`` 不重写文件(连 mtime 都不碰);
- 读取层只做一件事:在 ``ann_date <= date`` 的行里取公告日最新的一条,
  同一公告日再按报告期取最新的一条。绝不按 report_period 偷看未来。

模块不依赖网络与因子引擎,可独立使用;:func:`fundamentals_as_of` 是给因子引擎
接入用的薄适配层。

Caveat(调用方需知):
    1. ``FinancialRecord`` 是 frozen dataclass,但 ``fields`` 按 API 契约仍是普通
       ``dict``(构造时会复制一份,避免外部改动传入的 dict);frozen 只阻止属性重绑,
       调用方不应原地修改 ``record.fields``。
    2. ``put`` 的 ``source`` 参数只是缺省值:记录自带 ``source`` 时以记录为准。
    3. 同一 key 的字段值若不同(数据源"修订"了同一期数据),先写入的版本胜出,
       不做覆盖 —— 这是不可变纪律的直接后果。想换口径请换 ``source``。
    4. ``_safe_oid`` 会把路径不安全字符替换成 ``_``,极端情况下不同 oid 可能
       收敛到同一文件名;正常 A 股 oid(如 ``000001.XSHE``)不受影响。
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime as _datetime
from numbers import Integral
from pathlib import Path
from typing import Any

import pandas as pd

__all__ = [
    "FUNDAMENTAL_FIELDS",
    "FinancialRecord",
    "FundamentalError",
    "AnnDateError",
    "validate_announcement",
    "FinancialStore",
    "pit_financials",
    "fundamentals_as_of",
]

#: 常见基本面字段(仅作清单,不限制实际写入的字段)。
FUNDAMENTAL_FIELDS: tuple[str, ...] = (
    "eps",
    "roe",
    "revenue",
    "net_profit",
    "total_assets",
    "total_liabilities",
    "operating_cash_flow",
)

_BASE_COLUMNS = ("oid", "report_period", "ann_date", "source", "fetched_at")
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COMPACT = re.compile(r"^\d{8}$")
_ISO_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T]")


class FundamentalError(ValueError):
    """基本面数据不可用:记录非法、文件损坏、字段与元数据冲突等。"""


class AnnDateError(FundamentalError):
    """公告日违规:日期格式非法、公告早于报告期、公告在未来(as_of 之后)。"""


def _normalize_date(value: Any, label: str) -> str:
    """把 YYYYMMDD / YYYY-MM-DD / pd.Timestamp / date 统一成 'YYYY-MM-DD'。

    严格校验日历日期(``2026-02-30`` 会被拒),不合法一律抛 :class:`AnnDateError`。
    """
    if value is None or isinstance(value, bool):
        raise AnnDateError(f"{label} 日期非法: {value!r}")
    try:
        if isinstance(value, Integral):
            text = str(int(value))
        elif isinstance(value, (_datetime, _date)) or hasattr(value, "strftime"):
            # pd.Timestamp / datetime / date 都走这里;NaT 的 strftime 会抛 ValueError。
            text = value.strftime("%Y-%m-%d")
        else:
            text = str(value).strip()
        if _COMPACT.fullmatch(text):
            parsed = _datetime.strptime(text, "%Y%m%d")
        elif _ISO.fullmatch(text):
            parsed = _datetime.strptime(text, "%Y-%m-%d")
        else:
            prefix = _ISO_PREFIX.match(text)
            if prefix is None:
                raise ValueError("仅接受 YYYYMMDD 或 YYYY-MM-DD")
            parsed = _datetime.strptime(prefix.group(1), "%Y-%m-%d")
    except (TypeError, ValueError, OverflowError) as exc:
        raise AnnDateError(f"{label} 日期非法: {value!r} ({exc})") from exc
    return parsed.strftime("%Y-%m-%d")


def validate_announcement(
    ann_date: str | int | pd.Timestamp,
    report_period: str | int | pd.Timestamp,
    *,
    as_of: str | int | pd.Timestamp | None = None,
) -> None:
    """校验公告日的基本纪律,不合法抛 :class:`AnnDateError`。

    - ``ann_date < report_period``:公告早于报告期结束,不可能;
    - 给定 ``as_of`` 时 ``ann_date > as_of``:那一刻这份财报还不存在(未来函数);
    - 三种日期都必须是可解析的合法日历日。

    返回 ``None``;规范化后的日期请从 :attr:`FinancialRecord.key` 或记录字段读取。
    """
    ann = _normalize_date(ann_date, "ann_date")
    period = _normalize_date(report_period, "report_period")
    if ann < period:
        raise AnnDateError(
            f"ann_date {ann} < report_period {period}: 公告早于报告期结束,不可能"
        )
    if as_of is not None:
        cutoff = _normalize_date(as_of, "as_of")
        if ann > cutoff:
            raise AnnDateError(
                f"ann_date {ann} > as_of {cutoff}: 未来公告,回测时不可知"
            )


@dataclass(frozen=True)
class FinancialRecord:
    """一条财务记录(报告期 + 公告日 + 字段值),不可变且按 key 去重。"""

    oid: str
    report_period: str
    ann_date: str
    fields: dict[str, float | str | None]
    source: str = ""
    fetched_at: str = ""

    def __post_init__(self) -> None:
        # 规范化日期、复制字段:构造后外部改动原始 dict / 日期对象不影响本记录。
        object.__setattr__(self, "oid", str(self.oid))
        object.__setattr__(self, "report_period", _normalize_date(self.report_period, "report_period"))
        object.__setattr__(self, "ann_date", _normalize_date(self.ann_date, "ann_date"))
        object.__setattr__(self, "source", str(self.source or ""))
        object.__setattr__(self, "fetched_at", str(self.fetched_at or ""))
        object.__setattr__(
            self, "fields", {str(k): v for k, v in dict(self.fields or {}).items()}
        )

    @property
    def key(self) -> tuple[str, str, str, str]:
        """去重键:(oid, report_period, ann_date, source)。"""
        return (self.oid, self.report_period, self.ann_date, self.source)

    def to_dict(self) -> dict[str, Any]:
        """转成可序列化普通 dict(``fields`` 复制,不改记录本身)。"""
        return {
            "oid": self.oid,
            "report_period": self.report_period,
            "ann_date": self.ann_date,
            "fields": dict(self.fields),
            "source": self.source,
            "fetched_at": self.fetched_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FinancialRecord:
        """从 dict / JSON 还原记录;字段缺失或格式错误抛 :class:`FundamentalError`。"""
        if not isinstance(data, Mapping):
            raise FundamentalError(f"FinancialRecord 必须是 dict,收到 {type(data).__name__}")
        try:
            return cls(
                oid=str(data["oid"]),
                report_period=data["report_period"],
                ann_date=data["ann_date"],
                fields=dict(data.get("fields") or {}),
                source=str(data.get("source") or ""),
                fetched_at=str(data.get("fetched_at") or ""),
            )
        except FundamentalError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise FundamentalError(f"FinancialRecord 字段缺失或格式错误: {exc}") from exc


def _missing(value: Any) -> bool:
    """NaN / NaT / pd.NA 都视作缺失(parquet 读回来的 NaN 要还原成 None)。"""
    if value is None:
        return True
    try:
        result = pd.isna(value)
    except (TypeError, ValueError):
        return False
    if isinstance(result, bool):
        return result
    if hasattr(result, "item"):  # np.bool_
        try:
            return bool(result.item())
        except (TypeError, ValueError):
            return False
    return False


def _clean(value: Any) -> Any:
    return None if _missing(value) else value


def _safe_oid(oid: str) -> str:
    """把 oid 收敛成安全、稳定、可读的文件名(与 raw_store._safe 同口径)。"""
    cleaned = _UNSAFE.sub("_", str(oid))[:120]
    if cleaned in ("", ".", ".."):
        return "empty" if not cleaned else f"_{cleaned}"
    return cleaned


def _arrow_table(rows: list[dict[str, Any]]) -> Any:
    """显式构造 pyarrow 表:元数据列 string,字段列按本批值推断 float64/string。

    显式 schema 避免 pandas 对 object 列的猜测在不同批次间漂移(同一列先是
    float 后混进 str 时,``to_parquet`` 会直接报错)。全缺失列用 string,读回是
    None,不会把缺失字段变成 NaN。
    """
    import pyarrow as pa

    fields = sorted({k for row in rows for k in row if k not in _BASE_COLUMNS})
    columns: dict[str, Any] = {}
    for name in _BASE_COLUMNS:
        columns[name] = pa.array(
            [None if row.get(name) is None else str(row.get(name)) for row in rows],
            type=pa.string(),
        )
    for name in fields:
        values = [_clean(row.get(name)) for row in rows]
        present = [v for v in values if v is not None]
        if any(isinstance(v, str) for v in present):
            columns[name] = pa.array(
                [None if v is None else str(v) for v in values], type=pa.string()
            )
        else:
            try:
                numbers = [None if v is None else float(v) for v in values]
            except (TypeError, ValueError) as exc:
                raise FundamentalError(f"字段 {name!r} 不是数值/字符串: {exc}") from exc
            columns[name] = pa.array(numbers, type=pa.float64())
    return pa.table(columns)


def _sort_key(row: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """PIT 排序:公告日 → 报告期 → source → fetched_at(后两项只做确定性兜底)。"""
    return (
        str(row.get("ann_date") or ""),
        str(row.get("report_period") or ""),
        str(row.get("source") or ""),
        str(row.get("fetched_at") or ""),
    )


def _filter_fields(values: Mapping[str, Any], fields: Sequence[str] | None) -> dict[str, Any]:
    """按 ``fields`` 过滤;请求的字段即使缺失也以 None 出现,保证返回形状稳定。"""
    if fields is None:
        return {k: v for k, v in values.items() if k not in _BASE_COLUMNS}
    return {str(name): values.get(str(name)) for name in fields}


class FinancialStore:
    """按 oid 分文件的不可变财务数据存储;默认根目录 ``~/.aquant/fundamentals``。"""

    def __init__(self, root: str | Path | None = None) -> None:
        # 延迟读 HOME:测试进程会在导入后改 HOME(见 tests/conftest.py)。
        self.root = (
            Path(root).expanduser()
            if root is not None
            else Path.home() / ".aquant" / "fundamentals"
        )
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _path(self, oid: str) -> Path:
        return self.root / f"{_safe_oid(oid)}.parquet"

    def _files(self) -> list[Path]:
        return sorted(p for p in self.root.glob("*.parquet") if p.is_file())

    @staticmethod
    def _read_rows(path: Path) -> list[dict[str, Any]]:
        try:
            frame = pd.read_parquet(path)
        except FundamentalError:
            raise
        except Exception as exc:  # noqa: BLE001 - 坏文件统一转成领域异常
            raise FundamentalError(f"财务 parquet 不可读: {path}: {exc}") from exc
        missing = [name for name in _BASE_COLUMNS if name not in frame.columns]
        if missing:
            raise FundamentalError(f"财务 parquet 缺少元数据列 {missing}: {path}")
        return [
            {str(k): _clean(v) for k, v in row.items()}
            for row in frame.to_dict("records")
        ]

    @staticmethod
    def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
        """临时文件 + 原子替换;落盘即置只读,从权限层阻止误改。"""
        import pyarrow.parquet as pq

        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=path.parent)
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            pq.write_table(_arrow_table(rows), tmp)
            tmp.chmod(0o444)
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def put(self, records: Sequence[FinancialRecord], *, source: str = "") -> int:
        """写入记录并返回**新增**条数;同 key 已存在时绝不触碰既有文件。

        全程先校验后写盘:任何一条公告日期违规都不产生半成品。记录自带 source
        时优先,否则用 ``source`` 参数兜底。同批重复 key 只写第一条。
        """
        prepared: list[tuple[FinancialRecord, str]] = []
        for rec in records:
            if not isinstance(rec, FinancialRecord):
                raise FundamentalError(f"put 只接受 FinancialRecord,收到 {type(rec).__name__}")
            validate_announcement(rec.ann_date, rec.report_period)
            bad = [name for name in rec.fields if name in _BASE_COLUMNS]
            if bad:
                raise FundamentalError(f"字段名与元数据列冲突: {bad}")
            prepared.append((rec, rec.source or str(source or "")))

        grouped: dict[str, list[tuple[FinancialRecord, str]]] = {}
        for rec, eff_source in prepared:
            grouped.setdefault(rec.oid, []).append((rec, eff_source))

        written = 0
        for oid, group in grouped.items():
            path = self._path(oid)
            existing = self._read_rows(path) if path.exists() else []
            keys = {
                (
                    str(row.get("oid")), str(row.get("report_period")),
                    str(row.get("ann_date")), str(row.get("source")),
                )
                for row in existing
            }
            new_rows: list[dict[str, Any]] = []
            for rec, eff_source in group:
                key = (oid, rec.report_period, rec.ann_date, eff_source)
                if key in keys:
                    continue
                keys.add(key)
                row: dict[str, Any] = {
                    "oid": oid,
                    "report_period": rec.report_period,
                    "ann_date": rec.ann_date,
                    "source": eff_source,
                    "fetched_at": rec.fetched_at,
                }
                row.update(rec.fields)
                new_rows.append(row)
                written += 1
            if not new_rows:
                continue  # 完全重复:不写盘、不改 mtime、不改权限位
            all_rows = existing + new_rows
            all_rows.sort(key=_sort_key)
            self._write_rows(path, all_rows)
        return written

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def as_of(
        self, oid: str, date: str, *, fields: Sequence[str] | None = None
    ) -> dict[str, float | str | None] | None:
        """PIT 核心:只取 ``ann_date <= date`` 的公告,返回最近一份的字段。

        排序键 ``(ann_date, report_period, source, fetched_at)``:公告日最新的
        胜出;同一公告日再按报告期取最新。没有任何已知公告时返回 ``None``。
        """
        cutoff = _normalize_date(date, "date")
        path = self._path(oid)
        if not path.exists():
            return None
        eligible = [
            row for row in self._read_rows(path)
            if str(row.get("oid")) == str(oid)
            and str(row.get("ann_date") or "") <= cutoff
        ]
        if not eligible:
            return None
        latest = max(eligible, key=_sort_key)
        return _filter_fields(latest, fields)

    def frame_as_of(self, date: str, *, oids: Sequence[str] | None = None) -> pd.DataFrame:
        """截至 ``date`` 的横截面:每个 oid 一行(``oid`` 列 + PIT 字段)。

        没有已知记录的 oid 也会保留一行,字段列为 ``None``/``NaN``;列按字段名
        排序,保证同一批 oid 的返回形状稳定。
        """
        targets = (
            list(self.oids()) if oids is None else list(dict.fromkeys(str(o) for o in oids))
        )
        rows: list[dict[str, Any]] = []
        field_names: set[str] = set()
        for oid in targets:
            latest = self.as_of(oid, date)
            if latest is None:
                rows.append({"oid": oid})
            else:
                rows.append({"oid": oid, **latest})
                field_names.update(latest)
        return pd.DataFrame(rows, columns=["oid", *sorted(field_names)])

    def timeline(self, oid: str) -> pd.DataFrame:
        """某 oid 的全部记录,按公告日升序;字段摊成列,同一行是一份 PIT 版本。"""
        path = self._path(oid)
        base = ["report_period", "ann_date", "source", "fetched_at"]
        if not path.exists():
            return pd.DataFrame(columns=base)
        rows = sorted(
            (row for row in self._read_rows(path) if str(row.get("oid")) == str(oid)),
            key=_sort_key,
        )
        fields = sorted({k for row in rows for k in row if k not in _BASE_COLUMNS})
        return pd.DataFrame(rows, columns=[*base, *fields])

    def sources(self) -> list[str]:
        """所有非空 source,去重排序。"""
        found = {
            str(row["source"])
            for path in self._files()
            for row in self._read_rows(path)
            if row.get("source")
        }
        return sorted(found)

    def oids(self) -> list[str]:
        """所有 oid(从文件内容读,不从文件名猜),去重排序。"""
        found = {
            str(row["oid"])
            for path in self._files()
            for row in self._read_rows(path)
            if row.get("oid") is not None
        }
        return sorted(found)


def pit_financials(
    records: Sequence[FinancialRecord], as_of: str
) -> dict[str, dict[str, float | str | None]]:
    """纯函数版 PIT:按 oid 分组,返回每个 oid 在 ``as_of`` 时可知的最新字段。

    规则(与 :meth:`FinancialStore.as_of` 一致):

    - ``ann_date > as_of`` 的公告**跳过**(当时还不可知,不是错误);
    - 排序 ``(ann_date, report_period, source)``,最后一条胜出;
    - ``ann_date < report_period`` 的非法记录抛 :class:`AnnDateError`。

    不写盘、不改动输入记录;返回的是字段 dict 的副本,调用方可自由修改。
    """
    cutoff = _normalize_date(as_of, "as_of")
    grouped: dict[str, list[FinancialRecord]] = {}
    for rec in records:
        if not isinstance(rec, FinancialRecord):
            raise FundamentalError(f"pit_financials 只接受 FinancialRecord,收到 {type(rec).__name__}")
        validate_announcement(rec.ann_date, rec.report_period)
        if rec.ann_date > cutoff:
            continue
        grouped.setdefault(rec.oid, []).append(rec)
    result: dict[str, dict[str, float | str | None]] = {}
    for oid, group in grouped.items():
        group.sort(key=lambda rec: (rec.ann_date, rec.report_period, rec.source, rec.fetched_at))
        result[oid] = dict(group[-1].fields)
    return result


def fundamentals_as_of(
    store_or_records: FinancialStore | Sequence[FinancialRecord],
    date: str,
    *,
    oid: str | None = None,
    fields: Sequence[str] | None = None,
) -> dict[str, float | str | None] | dict[str, dict[str, float | str | None]] | None:
    """因子引擎适配层:接受 FinancialStore 或记录序列,统一给出截至 date 的 PIT 值。

    - 给 ``oid``:返回该 oid 的字段 dict,未知/尚无公告时返回 ``None``;
    - 不给 ``oid``:返回 ``{oid: 字段dict}``(只含已有可知公告的 oid);
    - ``fields`` 用于筛选字段,请求的字段缺失时值为 ``None``。
    """
    if isinstance(store_or_records, FinancialStore):
        if oid is not None:
            found = store_or_records.as_of(str(oid), date)
            return None if found is None else _filter_fields(found, fields)
        result: dict[str, dict[str, float | str | None]] = {}
        for known_oid in store_or_records.oids():
            found = store_or_records.as_of(known_oid, date)
            if found is not None:
                result[known_oid] = _filter_fields(found, fields)
        return result

    mapped = pit_financials(store_or_records, date)
    if oid is not None:
        found = mapped.get(str(oid))
        return None if found is None else _filter_fields(found, fields)
    return {key: _filter_fields(value, fields) for key, value in mapped.items()}
