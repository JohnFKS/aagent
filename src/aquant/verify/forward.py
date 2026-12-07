"""信号样本外前瞻收益跟踪(借鉴 Kairos 的 strategy_runs 前瞻结算)。

信号日 T 命中的标的,按 **T+1 开盘价**入场、第 D+N 个交易日**收盘价**离场,
等权平均收益率与胜率(单位 %)。与回测互补:回测评估的是「策略整体」,本模块评估的是
「信号本身在市场里的后续表现」。

口径(与 Kairos 一致,纯函数可手算复核):
- 只结算已成熟的 horizon;成熟度按命中股中后市 bar 最多者判定,个别停牌不拖住整组;
- 停牌缺 bar / 无有效开盘价的标的跳过该档;
- 同一 id + 信号日只记一次(幂等锚点);已成熟的档位不会被后续 refresh 改写。

数据来自本地 bundle(h5 直读),不访问网络、不调用 LLM。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

__all__ = [
    "HORIZONS", "compute_forward_returns", "merge_forward", "load_bars_from_bundle",
    "SignalTracker", "default_forward_dir", "record_and_refresh",
]

HORIZONS = (1, 5, 10)
CODES_CAP = 800  # 与 Kairos 一致:防止单次查询标的过多
_CODES_CAP = CODES_CAP  # 兼容旧名


def _ymd(value: Any) -> str | None:
    """bundle 日期整数(YYYYMMDD 或 YYYYMMDDHHMMSS)/字符串 → 'YYYY-MM-DD'。"""
    if value is None:
        return None
    text = str(value).strip()
    if len(text) >= 14 and text.isdigit():
        text = text[:8]
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    if len(text) >= 10 and text[4] == "-":
        return text[:10]
    return None


def _num(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def compute_forward_returns(
    signal_date: str,
    codes: Iterable[str],
    bars_by_code: Mapping[str, Iterable[Mapping[str, Any]]],
    *,
    horizons: tuple[int, ...] = HORIZONS,
) -> dict[str, dict[str, float | int]]:
    """纯计算:返回 ``{"d1": {"n","avg","win"}, ...}``,只含已成熟档位。

    ``bars_by_code`` 的值为该标的在信号日之后的日线,元素含 date/open/close;
    函数内部会再次按日期过滤并排序,调用方无需预处理。avg/win 为百分数。
    """
    if not horizons:
        return {}
    signal = _ymd(signal_date)
    if signal is None:
        raise ValueError(f"signal_date 格式非法:{signal_date!r}(应为 YYYY-MM-DD)")
    need = max(horizons)
    series: dict[str, list[tuple[float, float]]] = {}
    seen: set[str] = set()
    for code in codes:
        code = str(code).strip()
        if not code or code in seen:
            continue
        seen.add(code)
        if len(seen) > CODES_CAP:
            break
        rows: list[tuple[str, float, float]] = []
        for bar in bars_by_code.get(code, []) or []:
            d = _ymd(bar.get("date") if isinstance(bar, Mapping) else None)
            o = _num(bar.get("open") if isinstance(bar, Mapping) else None)
            c = _num(bar.get("close") if isinstance(bar, Mapping) else None)
            if d is None or d <= signal or o is None or c is None or o <= 0:
                continue
            rows.append((d, o, c))
        rows.sort(key=lambda r: r[0])
        series[code] = [(o, c) for _, o, c in rows[:need]]

    # 全无后市数据 → 尚无成熟档位;个别停牌股不会拖住整组
    elapsed = max((len(s) for s in series.values()), default=0)
    out: dict[str, dict[str, float | int]] = {}
    for h in horizons:
        if h <= 0 or elapsed < h:
            continue
        rets = [s[h - 1][1] / s[0][0] - 1 for s in series.values() if len(s) >= h]
        out[f"d{h}"] = {
            "n": len(rets),
            "avg": round(100 * sum(rets) / len(rets), 2) if rets else 0.0,
            "win": round(100 * sum(1 for r in rets if r > 0) / len(rets), 1) if rets else 0.0,
        }
    return out


def merge_forward(
    existing: Mapping[str, Any] | None, computed: Mapping[str, Any]
) -> tuple[dict[str, Any], bool]:
    """幂等合并:已有档位保持不变;返回 (合并结果, 是否有新档位)。"""
    out = {k: v for k, v in (existing or {}).items()}
    changed = False
    for key, value in computed.items():
        if key not in out:
            out[key] = value
            changed = True
    return out, changed


def load_bars_from_bundle(
    bundle_path: str | Path, codes: Iterable[str], after_date: str
) -> dict[str, list[dict[str, Any]]]:
    """从 bundle  stocks.h5 读取信号日之后的日线(只读取请求的标的)。"""
    import h5py
    import pickle

    bundle = Path(bundle_path)
    signal = _ymd(after_date)
    if signal is None:
        raise ValueError(f"after_date 格式非法:{after_date!r}")
    with open(bundle / "instruments.pk", "rb") as f:
        instruments = pickle.load(f)
    wanted = {str(c).strip() for c in codes}
    out: dict[str, list[dict[str, Any]]] = {}
    with h5py.File(bundle / "stocks.h5", "r") as h5:
        for inst in instruments:
            oid = str(inst.get("order_book_id", ""))
            if oid not in wanted or oid not in h5:
                continue
            rows = []
            for row in h5[oid][:]:
                d = _ymd(int(row["datetime"]) // 1_000_000)
                if d is None or d <= signal:
                    continue
                rows.append({"date": d, "open": float(row["open"]), "close": float(row["close"])})
            rows.sort(key=lambda r: r["date"])
            out[oid] = rows
    return out


def default_forward_dir() -> Path:
    return Path.home() / ".aquant" / "forward"


class SignalTracker:
    """信号快照与前瞻收益的本地持久化(原子写入,重启可读)。"""

    def __init__(self, storage_dir: str | Path | None = None) -> None:
        self._dir = Path(storage_dir) if storage_dir is not None else default_forward_dir()
        self._lock = threading.RLock()

    def _path(self, sid: str) -> Path:
        return self._dir / f"{sid}.json"

    def _save(self, snapshot: dict[str, Any]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = self._dir / f".{snapshot['id']}.tmp"
        try:
            tmp.write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(tmp, self._path(snapshot["id"]))
        finally:
            tmp.unlink(missing_ok=True)

    def record(
        self, sid: str, signal_date: str, codes: Iterable[str], source: str | None = None
    ) -> dict[str, Any]:
        """幂等登记:同 id + 同信号日返回原快照;同 id 换信号日需换 id。"""
        if not str(sid).strip() or any(c in str(sid) for c in ("/", "\\", "..")):
            raise ValueError(f"id 非法:{sid!r}")
        signal = _ymd(signal_date)
        if signal is None:
            raise ValueError(f"signal_date 格式非法:{signal_date!r}")
        cleaned = list(dict.fromkeys(str(c).strip() for c in codes if str(c).strip()))
        if len(cleaned) > CODES_CAP:
            cleaned = cleaned[:CODES_CAP]
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            existing = self.get(sid)
            if existing is not None:
                if existing["signal_date"] != signal or existing["codes"] != cleaned:
                    raise ValueError(
                        f"信号快照 {sid} 已存在且信号日/标的列表不同;请使用新的 id"
                    )
                return existing
            snap = {
                "id": sid,
                "signal_date": signal,
                "codes": cleaned,
                "source": source,
                "created_at": now,
                "updated_at": now,
                "forward": {},
            }
            self._save(snap)
            return snap

    def refresh(
        self, sid: str, bars_by_code: Mapping[str, Iterable[Mapping[str, Any]]]
    ) -> dict[str, Any]:
        """增量结算已成熟的档位;已有档位永不改写。快照不存在抛 KeyError。"""
        with self._lock:
            snap = self.get(sid)
            if snap is None:
                raise KeyError(sid)
            computed = compute_forward_returns(
                snap["signal_date"], snap["codes"], bars_by_code
            )
            merged, changed = merge_forward(snap.get("forward"), computed)
            if changed:
                snap["forward"] = merged
                snap["updated_at"] = datetime.now().isoformat(timespec="seconds")
                self._save(snap)
            return snap

    def get(self, sid: str) -> dict[str, Any] | None:
        path = self._path(sid)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def list(self) -> list[dict[str, Any]]:
        if not self._dir.exists():
            return []
        out = []
        for path in sorted(self._dir.glob("*.json")):
            snap = self.get(path.stem)
            if snap is not None:
                out.append(snap)
        return sorted(out, key=lambda s: s.get("created_at", ""), reverse=True)


def _tracker() -> SignalTracker:
    """进程内单例(REST 与 MCP direct 共用同一份本地数据)。"""
    global _TRACKER
    if _TRACKER is None:
        _TRACKER = SignalTracker()
    return _TRACKER


_TRACKER: SignalTracker | None = None


def record_and_refresh(
    sid: str,
    signal_date: str,
    codes: Iterable[str],
    bundle_path: str | Path | None = None,
    *,
    source: str | None = None,
    tracker: SignalTracker | None = None,
) -> dict[str, Any]:
    """登记 + 立即用本地 bundle 结算已成熟档位(REST / MCP 共用)。"""
    from aquant.config.schema import default_bundle_path

    store = tracker or _tracker()
    snap = store.record(sid, signal_date, codes, source)
    bundle = Path(bundle_path) if bundle_path else default_bundle_path()
    if not bundle.exists():
        raise FileNotFoundError(str(bundle))
    bars = load_bars_from_bundle(bundle, snap["codes"], snap["signal_date"])
    return store.refresh(sid, bars)
