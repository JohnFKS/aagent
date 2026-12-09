"""回测前数据质量闸门:数据不会报错,你得自己查。

回测引擎不会替你怀疑数据 —— 数据源静默返回空行、成交量 0 却不是停牌日、
价格出现 -1 或 NaN、日期重复/倒序等问题,都会让策略"看似跑通、结果全错"。
本模块在回测之前强制检查日线,产出结构化报告(错误/警告),可直接在 CLI
或流水线里用 ``report.raise_if_errors()`` / ``main()`` 的退出码拦截。

检查项(全部离线,不依赖网络):
- 结构:空表、非 DatetimeIndex、重复日期、日期未升序、缺必需列;
- 缺失值:必需列缺失率超过阈值(默认 5%)即拒绝;
- 价格/量:close <= 0、volume < 0、OHLC 自洽(high/low 必须包住 open/close);
- **零成交量**:当日不在停牌集合中即为错误(视频中的核心事故:源返回空数据
  被当成"没人交易",撮合器静默跳过);停牌日的 0 量是预期行为,不报错;
- 极端收盘价日收益(默认 |r| > 22%):默认警告,A 股拆股/分红会造成真实跳空,
  故不默认拒绝,可配置升级为错误;
- 日历连续性:期望交易日(YYYYMMDD int 或日期字符串)缺行且非停牌 → 警告/错误。

bundle 级检查直接解析 RQAlpha 的 h5 结构化数组与 trading_dates.npy,
**不在模块导入期导入 rqalpha**(也不在检查过程中导入),保持零重依赖。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

from aquant.data.provider import DAILY_COLUMNS

__all__ = [
    "QualityConfig",
    "Finding",
    "QualityReport",
    "DataQualityError",
    "validate_bars",
    "validate_bundle",
    "main",
]

ERROR = "error"
WARNING = "warning"
_SEVERITIES = (ERROR, WARNING)
# 零成交量/日历缺口等批量问题只列前几个样例,避免报告爆量
_SAMPLE_LIMIT = 5


def _check_severity(value: str, name: str) -> str:
    """校验并规范化 severity,防止静默写成未知级别。"""
    sev = str(value).lower()
    if sev not in _SEVERITIES:
        raise ValueError(f"{name} 只能是 'error' 或 'warning',收到 {value!r}")
    return sev


@dataclass
class QualityConfig:
    """质量闸门参数(``validate_bars`` / ``validate_bundle`` 共用)。

    :param max_missing_ratio: 必需列允许的最大缺失率(默认 5%)
    :param max_abs_daily_return: 收盘价日收益绝对值上限(默认 22%,A 股日涨跌幅口径)
    :param outlier_severity: 极端收益的级别,'warning'(默认)或 'error'
    :param continuity_severity: 日历缺口的级别,'warning'(默认)或 'error'
    :param require_positive_close: close 必须 > 0
    :param require_nonnegative_volume: volume 必须 >= 0
    :param check_ohlc: 检查 high/low 是否包住 open/close、high >= low
    :param check_calendar: 传入 expected calendar 时检查缺口
    """

    max_missing_ratio: float = 0.05
    max_abs_daily_return: float = 0.22
    outlier_severity: str = WARNING
    continuity_severity: str = WARNING
    require_positive_close: bool = True
    require_nonnegative_volume: bool = True
    check_ohlc: bool = True
    check_calendar: bool = True

    def __post_init__(self) -> None:
        self.outlier_severity = _check_severity(self.outlier_severity, "outlier_severity")
        self.continuity_severity = _check_severity(
            self.continuity_severity, "continuity_severity"
        )
        if not 0.0 <= float(self.max_missing_ratio) <= 1.0:
            raise ValueError("max_missing_ratio 必须在 [0, 1] 内")
        if float(self.max_abs_daily_return) <= 0.0:
            raise ValueError("max_abs_daily_return 必须为正数")


@dataclass
class Finding:
    """一条质量发现。

    :param severity: 'error'(必须拦截)或 'warning'(提示)
    :param code: 稳定的机器可读代码,如 'ZERO_VOLUME_NOT_SUSPENDED'
    :param message: 中文可读描述
    :param oid: 合约代码(可为空)
    :param date: 相关日期 'YYYY-MM-DD'(可为空)
    """

    severity: str
    code: str
    message: str
    oid: str | None = None
    date: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
            "oid": self.oid,
            "date": self.date,
        }

    def __str__(self) -> str:
        head = f"[{self.severity.upper()}] {self.code}"
        if self.oid:
            head += f" {self.oid}"
        if self.date:
            head += f" {self.date}"
        return f"{head}: {self.message}"


@dataclass
class QualityReport:
    """质量报告:发现列表 + 聚合/序列化/拦截接口。"""

    findings: list[Finding] = field(default_factory=list)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == ERROR]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == WARNING]

    @property
    def ok(self) -> bool:
        """无 error 即可放行(warning 不阻断回测)。"""
        return not self.errors

    def add(
        self,
        severity: str,
        code: str,
        message: str,
        *,
        oid: str | None = None,
        date: str | None = None,
    ) -> Finding:
        """追加一条发现并返回它。"""
        if severity not in _SEVERITIES:
            raise ValueError(f"severity 只能是 'error' 或 'warning',收到 {severity!r}")
        finding = Finding(severity, code, message, oid, date)
        self.findings.append(finding)
        return finding

    def extend(self, other: QualityReport) -> None:
        """合并另一份报告(validate_bundle 聚合逐合约结果用)。"""
        self.findings.extend(other.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "n_errors": len(self.errors),
            "n_warnings": len(self.warnings),
            "findings": [f.to_dict() for f in self.findings],
        }

    def raise_if_errors(self) -> None:
        """存在 error 时抛出 :class:`DataQualityError`,否则静默通过。"""
        if not self.ok:
            raise DataQualityError(self)

    def __str__(self) -> str:
        return (
            f"质量检查:{'通过' if self.ok else '未通过'} "
            f"({len(self.errors)} 项错误,{len(self.warnings)} 项警告)"
        )


class DataQualityError(Exception):
    """质量闸门拒绝异常:携带完整报告,消息含摘要与逐条错误。"""

    def __init__(self, report: QualityReport) -> None:
        self.report = report
        errors = report.errors
        lines = [f"数据质量闸门未通过:{len(errors)} 项错误,{len(report.warnings)} 项警告"]
        lines.extend(f"  {f}" for f in errors[:_SAMPLE_LIMIT])
        if len(errors) > _SAMPLE_LIMIT:
            lines.append(f"  … 其余 {len(errors) - _SAMPLE_LIMIT} 项见 report.findings")
        super().__init__("\n".join(lines))


# ---------------------------------------------------------------------------
# 日期/数值工具
# ---------------------------------------------------------------------------

def _to_date_int8(value: Any) -> int | None:
    """把 int(8/14 位)、字符串、date/Timestamp 统一为 YYYYMMDD int。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int,)) or hasattr(value, "dtype"):
        try:
            v = int(value)
        except (TypeError, ValueError, OverflowError):
            v = -1
        if v >= 10 ** 12:  # YYYYMMDDHHMMSS
            v //= 10 ** 6
        if 10 ** 7 <= v < 10 ** 8:
            return v
    if isinstance(value, str):
        text = value.strip().replace("-", "").replace("/", "")
        if text.isdigit() and len(text) == 8:
            return int(text)
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(ts):
        return None
    return int(ts.year * 10000 + ts.month * 100 + ts.day)


def _normalise_dates(values: Iterable[Any] | None) -> set[int]:
    """日历/停牌集合 → YYYYMMDD int 集合(无法解析的元素静默跳过)。"""
    if values is None:
        return set()
    if isinstance(values, dict):
        values = values.keys()
    try:
        return {d for v in values if (d := _to_date_int8(v)) is not None}
    except TypeError:
        return set()


def _int8_str(value: int) -> str:
    return f"{value // 10000:04d}-{value // 100 % 100:02d}-{value % 100:02d}"


def _date_str(value: Any) -> str | None:
    d = _to_date_int8(value)
    return _int8_str(d) if d is not None else None


# ---------------------------------------------------------------------------
# 单合约日线检查
# ---------------------------------------------------------------------------

def validate_bars(
    df: pd.DataFrame,
    *,
    oid: str = "",
    calendar=None,
    suspended=None,
    config: QualityConfig | None = None,
) -> QualityReport:
    """检查单只合约日线(真实价、DatetimeIndex 升序)并返回报告。

    :param df: 日线(列同 ``DAILY_COLUMNS``)
    :param oid: 合约代码,仅用于报告标注
    :param calendar: 期望交易日序列(YYYYMMDD int / 日期字符串 / Timestamp)
    :param suspended: 停牌交易日序列(同上口径);停牌日的零成交量不算异常
    :param config: 质量参数;None 用默认配置
    """
    cfg = config or QualityConfig()
    report = QualityReport()
    susp = _normalise_dates(suspended)

    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        report.add(ERROR, "EMPTY_FRAME", "日线为空或不是 DataFrame,回测无数据可用", oid=oid)
        return report

    # --- 索引:协议要求 DatetimeIndex 升序且不重复;日期字符串可自动归一 ---
    index = df.index
    if not isinstance(index, pd.DatetimeIndex):
        try:
            index = pd.DatetimeIndex(pd.to_datetime(index, format="mixed"))
        except (TypeError, ValueError):
            report.add(
                ERROR, "INDEX_INVALID",
                f"索引不是可解析的日期(DatetimeIndex):{type(df.index).__name__}", oid=oid,
            )
            return report
    if index.has_duplicates:
        dup = index[index.duplicated()][0]
        report.add(
            ERROR, "DUPLICATE_DATES",
            f"存在重复日期 {len(index[index.duplicated()])} 个(如 {_date_str(dup)})",
            oid=oid, date=_date_str(dup),
        )
    if not index.is_monotonic_increasing:
        report.add(
            ERROR, "UNSORTED_DATES",
            f"日期未升序排列(首日 {_date_str(index[0])} > 末日 {_date_str(index[-1])})",
            oid=oid, date=_date_str(index[0]),
        )

    # --- 列结构 ---
    missing_cols = [c for c in DAILY_COLUMNS if c not in df.columns]
    if missing_cols:
        report.add(
            ERROR, "MISSING_COLUMNS",
            f"缺少必需列:{', '.join(missing_cols)}", oid=oid,
        )
    cols = [c for c in DAILY_COLUMNS if c in df.columns]
    if not cols:
        return report

    # --- 缺失率(按必需列单元格计) ---
    missing_per_col = df[cols].isna().sum()
    n_missing = int(missing_per_col.sum())
    ratio = n_missing / (len(df) * len(cols))
    if ratio > cfg.max_missing_ratio:
        top = ", ".join(f"{c}={int(missing_per_col[c])}"
                        for c in missing_per_col.sort_values(ascending=False).index[:3])
        report.add(
            ERROR, "MISSING_VALUES",
            f"必需列缺失率 {ratio:.2%} 超过阈值 {cfg.max_missing_ratio:.2%}"
            f"({n_missing}/{len(df) * len(cols)} 格;{top})",
            oid=oid,
        )

    close = pd.to_numeric(df["close"], errors="coerce") if "close" in df else None
    volume = pd.to_numeric(df["volume"], errors="coerce") if "volume" in df else None

    # --- 非正收盘价 ---
    if cfg.require_positive_close and close is not None:
        bad = close <= 0
        if bool(bad.any()):
            first = bad[bad].index[0]
            report.add(
                ERROR, "NON_POSITIVE_CLOSE",
                f"close <= 0 共 {int(bad.sum())} 天(如 {_date_str(first)}={close.loc[first]})",
                oid=oid, date=_date_str(first),
            )

    # --- 负成交量 ---
    if cfg.require_nonnegative_volume and volume is not None:
        bad = volume < 0
        if bool(bad.any()):
            first = bad[bad].index[0]
            report.add(
                ERROR, "NEGATIVE_VOLUME",
                f"volume < 0 共 {int(bad.sum())} 天(如 {_date_str(first)})",
                oid=oid, date=_date_str(first),
            )

    # --- 核心事故:零成交量却不在停牌集合(源返回空被当成"无交易") ---
    if volume is not None:
        bad = volume == 0
        bad_dates = [d for d in bad[bad].index if _to_date_int8(d) not in susp]
        if bad_dates:
            first = bad_dates[0]
            sample = ", ".join(_date_str(d) for d in bad_dates[:_SAMPLE_LIMIT])
            report.add(
                ERROR, "ZERO_VOLUME_NOT_SUSPENDED",
                f"成交量=0 但当日不在停牌集合,共 {len(bad_dates)} 天({sample});"
                "疑似数据源返回空却被当作无交易,严禁进入回测",
                oid=oid, date=_date_str(first),
            )

    # --- 僵尸报价:成交量 0 且价格与前一交易日完全相同(移植自 a-stock-data 的 is_stale) ---
    # 常见于退市/北交所老号段迁移:接口仍返回看似正常的 LastClose,但价格定格。
    if close is not None and volume is not None:
        frozen = ((volume == 0) & (close == close.shift(1)) & (close.shift(1) > 0)).fillna(False)
        frozen_dates = [d for d in frozen[frozen].index if _to_date_int8(d) not in susp]
        if frozen_dates:
            first = frozen_dates[0]
            report.add(
                WARNING, "STALE_FROZEN_QUOTE",
                f"零成交量且收盘价与上一交易日完全相同共 {len(frozen_dates)} 天"
                f"(如 {_date_str(first)});疑似僵尸报价/退市或北交所老号段迁移,请核对代码与行情",
                oid=oid, date=_date_str(first),
            )

    # --- OHLC 自洽 ---
    if cfg.check_ohlc and all(c in df for c in ("open", "high", "low", "close")):
        o = pd.to_numeric(df["open"], errors="coerce")
        h = pd.to_numeric(df["high"], errors="coerce")
        low = pd.to_numeric(df["low"], errors="coerce")
        hi_ref = np.maximum(o, close)
        lo_ref = np.minimum(o, close)
        checks = (
            ("OHLC_HIGH_TOO_LOW", h < hi_ref, "high < max(open, close)"),
            ("OHLC_LOW_TOO_HIGH", low > lo_ref, "low > min(open, close)"),
            ("OHLC_HIGH_LOW_INVERTED", h < low, "high < low"),
        )
        for code, bad, desc in checks:
            if bool(bad.any()):
                first = bad[bad].index[0]
                report.add(
                    ERROR, code,
                    f"{desc} 共 {int(bad.sum())} 天(如 {_date_str(first)})",
                    oid=oid, date=_date_str(first),
                )

    # --- 极端收盘价日收益(未复权价遇拆股/分红会真实跳空,默认仅警告) ---
    if close is not None and len(close) >= 2:
        ret = close / close.shift(1) - 1.0
        bad = (ret.abs() > cfg.max_abs_daily_return).fillna(False)
        if bool(bad.any()):
            first = bad[bad].index[0]
            largest = float(ret.abs().max())
            report.add(
                cfg.outlier_severity, "EXTREME_DAILY_RETURN",
                f"收盘价日收益绝对值 > {cfg.max_abs_daily_return:.2%} 共 {int(bad.sum())} 天"
                f"(最大 {largest:.2%},如 {_date_str(first)});请核对是否漏复权/拆股或行情错误",
                oid=oid, date=_date_str(first),
            )

    # --- 日历连续性(停牌日不算缺口) ---
    if cfg.check_calendar and calendar is not None:
        expected = _normalise_dates(calendar)
        actual = {d for v in index if (d := _to_date_int8(v)) is not None}
        gaps = sorted(expected - actual - susp)
        if gaps:
            sample = ", ".join(_int8_str(d) for d in gaps[:_SAMPLE_LIMIT])
            report.add(
                cfg.continuity_severity, "CALENDAR_GAP",
                f"期望交易日缺行 {len(gaps)} 天且非停牌({sample})",
                oid=oid, date=_int8_str(gaps[0]),
            )

    return report


# ---------------------------------------------------------------------------
# bundle 级检查
# ---------------------------------------------------------------------------

_BAR_DTYPES = ("stocks.h5", "funds.h5")  # 跳过 indexes.h5/futures.h5(合成基准/空文件)


def _h5_arrays(path: Path) -> dict[str, Any]:
    """读取 h5 中所有 dataset 为 {oid: ndarray};文件缺失返回空 dict。"""
    import h5py  # 延迟导入:validate_bars / 模块导入不依赖 h5py

    if not path.exists():
        return {}
    arrays: dict[str, Any] = {}

    def visit(name: str, obj) -> None:
        if isinstance(obj, h5py.Dataset):
            arrays[name.strip("/").split("/")[-1]] = np.asarray(obj)

    with h5py.File(path, "r") as h5:
        h5.visititems(visit)
    return arrays


def _frame_from_bar_array(arr) -> pd.DataFrame:
    """RQAlpha SecuritiesDayBarStore 结构化数组 → 日线 DataFrame。"""
    names = arr.dtype.names
    if names is None or "datetime" not in names:
        raise ValueError("bar dataset 不是含 datetime 字段的结构化数组")
    raw = np.asarray(arr["datetime"]).astype(np.int64).astype(str)
    if len(raw) and all(len(s) >= 14 for s in raw):
        dates = pd.to_datetime([s[:14] for s in raw], format="%Y%m%d%H%M%S")
    elif len(raw) and all(len(s) >= 8 for s in raw):
        dates = pd.to_datetime([s[:8] for s in raw], format="%Y%m%d")
    else:
        raise ValueError(f"无法解析 bar datetime(样例 {raw[:3].tolist()})")
    data = {c: np.asarray(arr[c]) for c in DAILY_COLUMNS if c in names}
    return pd.DataFrame(data, index=pd.DatetimeIndex(dates))


def validate_bundle(
    bundle_dir: str | Path,
    *,
    config: QualityConfig | None = None,
    max_instruments: int | None = None,
) -> QualityReport:
    """检查一个 RQAlpha bundle 中全部真实合约(stocks.h5 + funds.h5)。

    :param bundle_dir: bundle 目录
    :param config: 质量参数
    :param max_instruments: 最多检查多少只合约(按 oid 排序,用于大体量 bundle 抽样);
        None 表示全量。截断会记 warning,不会静默少查。
    :returns: 聚合报告(每条发现带 oid 标签)
    """
    cfg = config or QualityConfig()
    report = QualityReport()
    root = Path(bundle_dir)
    if not root.is_dir():
        report.add(ERROR, "BUNDLE_MISSING", f"bundle 目录不存在:{root}")
        return report
    if max_instruments is not None and max_instruments < 1:
        raise ValueError("max_instruments 必须 >= 1")

    # 日历(trading_dates.npy:int64 YYYYMMDD 升序)
    calendar: set[int] | None = None
    cal_path = root / "trading_dates.npy"
    if not cal_path.exists():
        report.add(WARNING, "CALENDAR_MISSING", "缺 trading_dates.npy,跳过日历连续性检查")
    else:
        try:
            calendar = _normalise_dates(np.load(cal_path, allow_pickle=False).tolist())
        except Exception as exc:  # noqa: BLE001 文件损坏不应中断其他检查
            report.add(WARNING, "CALENDAR_UNREADABLE", f"trading_dates.npy 读取失败:{exc}")

    # 停牌集合(suspended_days.h5:每 oid 一个 int64 YYYYMMDD 数组)
    suspended: dict[str, set[int]] = {}
    susp_path = root / "suspended_days.h5"
    if not susp_path.exists():
        report.add(WARNING, "SUSPENSIONS_UNAVAILABLE", "缺 suspended_days.h5:零成交量将无法豁免停牌日")
    else:
        try:
            suspended = {oid: _normalise_dates(arr)
                         for oid, arr in _h5_arrays(susp_path).items()}
        except Exception as exc:  # noqa: BLE001 格式意外时优雅降级
            report.add(WARNING, "SUSPENSIONS_UNREADABLE", f"suspended_days.h5 读取失败:{exc}")

    frames: dict[str, pd.DataFrame] = {}
    for name in _BAR_DTYPES:
        path = root / name
        if not path.exists():
            report.add(WARNING, "BAR_STORE_MISSING", f"缺 {name},该类别合约未检查")
            continue
        try:
            arrays = _h5_arrays(path)
        except Exception as exc:  # noqa: BLE001
            report.add(ERROR, "BAR_STORE_UNREADABLE", f"{name} 读取失败:{exc}")
            continue
        for oid in sorted(arrays):
            try:
                frames[oid] = _frame_from_bar_array(arrays[oid])
            except Exception as exc:  # noqa: BLE001 单只坏了不拖垮整批
                report.add(ERROR, "BAR_DECODE_FAILED", f"{name}[{oid}] 解析失败:{exc}", oid=oid)

    if not frames:
        report.add(ERROR, "NO_BARS_FOUND", "stocks.h5 / funds.h5 中没有可检查的合约日线")
        return report

    oids = sorted(frames)
    if max_instruments is not None and len(oids) > max_instruments:
        report.add(
            WARNING, "INSTRUMENT_LIMIT",
            f"合约数 {len(oids)} 超过 max_instruments={max_instruments},仅检查前 "
            f"{max_instruments} 只(按 oid 排序)",
        )
        oids = oids[:max_instruments]

    for oid in oids:
        df = frames[oid]
        cal = None
        if calendar is not None and not df.empty:
            first, last = _to_date_int8(df.index[0]), _to_date_int8(df.index[-1])
            # 上市/退市导致的区间外日历不算缺口
            cal = [d for d in sorted(calendar) if first is not None and last is not None
                   and first <= d <= last]
        report.extend(validate_bars(
            df, oid=oid, calendar=cal, suspended=suspended.get(oid), config=cfg,
        ))
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    """CLI:python -m aquant.data.quality BUNDLE [--json] [参数]。

    :returns: 0 = 无错误(可有警告),1 = 存在错误,2 = 参数/目录错误
    """
    parser = argparse.ArgumentParser(
        prog="python -m aquant.data.quality",
        description="回测前数据质量闸门:检查 bundle 内全部真实合约日线",
    )
    parser.add_argument("bundle", help="bundle 目录(含 stocks.h5/funds.h5/trading_dates.npy)")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出完整报告")
    parser.add_argument("--max-missing-ratio", type=float, default=0.05,
                        help="必需列缺失率上限(默认 0.05)")
    parser.add_argument("--max-abs-daily-return", type=float, default=0.22,
                        help="收盘价日收益绝对值上限(默认 0.22)")
    parser.add_argument("--max-instruments", type=int, default=None,
                        help="最多检查多少只合约(默认全量)")
    args = parser.parse_args(argv)

    try:
        config = QualityConfig(
            max_missing_ratio=args.max_missing_ratio,
            max_abs_daily_return=args.max_abs_daily_return,
        )
        report = validate_bundle(
            args.bundle, config=config, max_instruments=args.max_instruments,
        )
    except ValueError as exc:
        print(f"参数错误:{exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        for finding in report.findings:
            print(finding)
        print(report)
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
