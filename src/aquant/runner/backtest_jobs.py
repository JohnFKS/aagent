"""后台回测任务管理:提交、状态查询、取消、记录持久化。

记录落盘在 ``~/.aquant/backtest_jobs/<id>.json``(原子写入),进程重启后自动
恢复;重启时仍在 running 的任务标记为 ``interrupted``,不会永远卡在进行中。
回测本身仍在独立子进程执行,取消通过 threading.Event 通知 run_backtest 终止子进程。

``result_payload_fn`` 是可选的"结果定型"钩子:API 层传入后,完成时的结果会
立即转成 API 响应结构(JSON 友好、体积受控)再落盘,重启后读到的详情与重启前
完全一致;直接实例化管理器(如单元测试)不传时保留 runner 的原始返回值。
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

__all__ = ["BacktestJob", "BacktestJobManager", "default_jobs_dir"]

_INTERRUPTED_ERROR = "服务重启时任务仍在运行,已标记为中断;请重新提交回测。"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def default_jobs_dir() -> Path:
    """回测记录目录(测试可通过 monkeypatch HOME 或显式 storage_dir 隔离)。"""
    return Path.home() / ".aquant" / "backtest_jobs"


def _jsonable(value: Any) -> Any:
    """把 runner 结果里的 DataFrame / dataclass / numpy 标量等转成 JSON 友好值。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            return _jsonable(value.to_dict())
        except Exception:  # noqa: BLE001 - 落盘是旁路增强,失败退回字符串
            pass
    if hasattr(value, "item") and callable(value.item):  # numpy scalar
        try:
            return value.item()
        except Exception:  # noqa: BLE001
            pass
    if hasattr(value, "isoformat") and callable(value.isoformat):
        try:
            return value.isoformat()
        except Exception:  # noqa: BLE001
            pass
    return str(value)


@dataclass
class BacktestJob:
    id: str
    request: dict[str, Any]
    status: str = "running"
    created_at: str = field(default_factory=_now)
    started_at: str | None = None
    finished_at: str | None = None
    result: Any = None
    error: str | None = None
    error_kind: str | None = None
    # 校验拦截时附带 verdict dict,供前端展示 findings(与同步 /api/backtest 对齐)
    error_verdict: Any = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = field(default=None, repr=False)
    progress_id: str | None = None
    # True 表示 result 已是 API 响应结构(而非 runner 原始对象),读取时不再二次转换
    result_persisted: bool = False

    @property
    def elapsed_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        end = datetime.fromisoformat(self.finished_at) if self.finished_at else datetime.now()
        return round((end - datetime.fromisoformat(self.started_at)).total_seconds(), 2)

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "elapsed_seconds": self.elapsed_seconds,
            "start": self.request.get("start"),
            "end": self.request.get("end"),
            "strategy_name": self.request.get("strategy_name") or "platform_strategy",
            "error": self.error,
        }

    def detail(self) -> dict[str, Any]:
        return {
            **self.summary(),
            "request": self.request,
            "result": self.result,
            "error_verdict": self.error_verdict,
            "progress_id": self.progress_id or self.id,
        }


class BacktestJobManager:
    _PERSISTED_FIELDS = (
        "id", "request", "status", "created_at", "started_at", "finished_at",
        "result", "error", "error_kind", "error_verdict", "progress_id", "result_persisted",
    )

    def __init__(
        self,
        max_jobs: int = 100,
        storage_dir: Path | str | None = None,
        *,
        persist: bool = True,
        result_payload_fn: Callable[[dict[str, Any], Any], Any] | None = None,
    ) -> None:
        self._jobs: dict[str, BacktestJob] = {}
        self._max_jobs = max_jobs
        self._lock = threading.RLock()
        self._persist = persist
        self._dir = Path(storage_dir) if storage_dir is not None else default_jobs_dir()
        self._result_payload_fn = result_payload_fn
        if self._persist:
            self._load()

    # ---- 落盘 -------------------------------------------------------------
    def _path(self, jid: str) -> Path:
        return self._dir / f"{jid}.json"

    def _save(self, job: BacktestJob) -> None:
        """调用方须持有 _lock;临时文件 + os.replace 保证原子性。"""
        if not self._persist:
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        rec = {name: getattr(job, name) for name in self._PERSISTED_FIELDS}
        tmp = self._dir / f".{job.id}.{uuid.uuid4().hex[:6]}.tmp"
        try:
            tmp.write_text(
                json.dumps(rec, ensure_ascii=False, default=_jsonable), encoding="utf-8"
            )
            os.replace(tmp, self._path(job.id))
        finally:
            tmp.unlink(missing_ok=True)

    def _remove_file(self, jid: str) -> None:
        if self._persist:
            self._path(jid).unlink(missing_ok=True)

    def _load(self) -> None:
        if not self._dir.exists():
            return
        for path in sorted(self._dir.glob("*.json")):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
                if rec.get("id") != path.stem:
                    continue
                kwargs = {k: rec[k] for k in self._PERSISTED_FIELDS if k in rec}
                job = BacktestJob(**kwargs)
                if job.status == "running":
                    job.status = "interrupted"
                    job.error = _INTERRUPTED_ERROR
                    job.error_kind = "Interrupted"
                    job.finished_at = job.finished_at or _now()
                    self._save(job)  # 把中断状态固化到磁盘,避免下次重启重复判定
                self._jobs[job.id] = job
            except Exception:  # noqa: BLE001 - 单个坏记录不能阻断服务启动
                continue

    # ---- 任务操作 ---------------------------------------------------------
    def submit(
        self,
        request: dict[str, Any],
        runner: Callable[[dict[str, Any], threading.Event], Any],
        job_id: str | None = None,
    ) -> BacktestJob:
        job = BacktestJob(id=job_id or f"bt_{uuid.uuid4().hex[:10]}", request=dict(request))
        job.started_at = _now()
        job.progress_id = request.get("_progress_id")

        def target() -> None:
            try:
                result = runner(job.request, job.cancel_event)
                if self._result_payload_fn is not None:
                    try:
                        job.result = self._result_payload_fn(job.request, result)
                        job.result_persisted = True
                    except Exception:  # noqa: BLE001 - 定型失败不影响内存结果
                        job.result = result
                else:
                    job.result = result
                job.status = "completed"
            except Exception as exc:
                job.error = str(exc)
                job.error_kind = type(exc).__name__
                verdict = getattr(exc, "verdict", None)
                if verdict is not None:
                    job.error_verdict = (
                        verdict.to_dict() if hasattr(verdict, "to_dict") else verdict
                    )
                job.status = "cancelled" if job.error_kind == "BacktestCancelled" else "failed"
            finally:
                job.finished_at = _now()
                with self._lock:
                    self._save(job)

        thread = threading.Thread(
            target=target, name=f"backtest-{job.id}", daemon=True
        )
        job.thread = thread
        with self._lock:
            self._jobs[job.id] = job
            self._save(job)
            self._trim()
        thread.start()
        return job

    def _trim(self) -> None:
        """调用方须持有 _lock;被裁剪的记录同步删除磁盘文件。"""
        finished = [j for j in self._jobs.values() if j.status != "running"]
        finished.sort(key=lambda j: j.created_at)
        excess = len(self._jobs) - self._max_jobs
        for job in finished[:max(0, excess)]:
            self._jobs.pop(job.id, None)
            self._remove_file(job.id)

    def cancel(self, jid: str) -> bool:
        with self._lock:
            job = self._jobs.get(jid)
            if job is None or job.status != "running" or job.cancel_event.is_set():
                return False
            job.cancel_event.set()
            self._save(job)
            return True

    def get(self, jid: str) -> BacktestJob | None:
        with self._lock:
            return self._jobs.get(jid)

    def list(self, status: str | None = None) -> list[BacktestJob]:
        with self._lock:
            jobs = list(self._jobs.values())
        if status:
            jobs = [j for j in jobs if j.status == status]
        return sorted(jobs, key=lambda j: j.created_at, reverse=True)
