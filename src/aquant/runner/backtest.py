"""回测执行器:RQAlpha 6.5.0 的安全封装。

执行流程(硬门禁语义):
1. 用 Layer 3 默认参数构造 run 配置(用户覆盖原样并入);
2. **先过 Layer 1 校验**(AST + 配置 lint),含 error 一律拒绝执行;
3. 在**子进程**中调用 rqalpha.run_file(策略代码永不进入平台进程);
4. 解析 sys_analyser 的结果文件为 BacktestResult。

豁免机制:AQUANT_ALLOW_UNSAFE=1 时跳过 error 拦截,结果打 unsafe 标记,
仅供研究对比,平台 API/报告会显著标注。
"""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from aquant.config.schema import build_run_config, default_bundle_path
from aquant.data.build_bundle import main as build_bundle_main
from aquant.runner import _worker
from aquant.validation.findings import Finding, RuleId, Severity, Verdict
from aquant.validation.validator import validate_strategy

# 向后兼容的旧名(实现收敛到 config.default_bundle_path,口径唯一)
DEFAULT_BUNDLE_PATH = default_bundle_path()

# 自动构建开关:若 AQUANT_AUTO_BUILD_BUNDLE=1 且 bundle 不存在,回测前自动构建
AUTO_BUILD_BUNDLE = os.environ.get("AQUANT_AUTO_BUILD_BUNDLE") == "1"


def ensure_bundle(
    bundle_path: Path,
    *,
    start: str | None = None,
    end: str | None = None,
    codes: list[str] | None = None,
) -> Path:
    """确保 bundle 存在;缺失时自动构建(需 AQUANT_AUTO_BUILD_BUNDLE=1)。

    自动构建使用默认主力(baostock)与默认标的集合;无法构建时保持原错误,
    不静默回退合成数据(合成默认拒绝,见 data/quality 纪律)。

    :param bundle_path: bundle 目录
    :param start/end: 构建区间(缺省用 baostock 默认 2021-01-01 ~ 2024-12-31)
    :param codes: 指定标的;缺省用默认液体大盘标的
    :return: bundle 目录(Path)
    """
    if bundle_path.exists() and (
        (bundle_path / "instruments.pk").exists()
        or (bundle_path / "trading_dates.npy").exists()
    ):
        return bundle_path

    import sys as _sys

    argv: list[str] = ["--out", str(bundle_path), "--source", "baostock"]
    if start:
        argv += ["--start", str(start)]
    if end:
        argv += ["--end", str(end)]
    if codes:
        argv += ["--codes", ",".join(codes)]
    else:
        argv += ["--codes", "000001.XSHG,600519.XSHG,000001.XSHE"]

    _old_argv = _sys.argv[:]
    _sys.argv = ["aquant.data.build_bundle"] + argv
    try:
        code = build_bundle_main(argv)
    finally:
        _sys.argv[:] = _old_argv
    if code not in (0, None):
        raise RuntimeError(f"自动构建 bundle 失败(exit={code})")
    if not ((bundle_path / "instruments.pk").exists()
            or (bundle_path / "trading_dates.npy").exists()):
        raise FileNotFoundError(f"自动构建未产出有效 bundle:{bundle_path}")
    return bundle_path


class StrategyValidationError(RuntimeError):
    """Layer 1 校验未通过,回测被拒绝。"""

    def __init__(self, verdict: Verdict) -> None:
        self.verdict = verdict
        super().__init__("策略校验未通过,拒绝执行回测:\n" + "\n".join(verdict.error_messages()))


class BacktestExecutionError(RuntimeError):
    """回测子进程失败。"""

    def __init__(self, returncode: int, stderr_tail: str) -> None:
        super().__init__(f"回测执行失败(exit={returncode}):\n{stderr_tail}")
        self.returncode = returncode


class BacktestCancelled(RuntimeError):
    """用户主动终止回测(后台任务取消)。"""


@dataclass
class BacktestResult:
    summary: dict
    portfolio: pd.DataFrame
    trades: list
    verdict: Verdict
    start: str
    end: str
    unsafe: bool = False
    elapsed_seconds: float = 0.0
    config_used: dict = field(default_factory=dict)
    config_fingerprint: str = ""   # 运行配置哈希(可复现性审计用)
    strategy_fingerprint: str = ""  # 策略代码哈希(同一指纹 ⇔ 同一代码)
    # 数据可复现性:冻结快照名/摘要 + 回测前质检报告摘要(见 data/snapshot.py、data/quality.py)
    data_snapshot: str = ""
    data_digest: str = ""
    data_quality: dict = field(default_factory=dict)
    # 本次回测的数据补齐结果(失败时根本不会走到这里);实盘相关性审查用
    bundle_extension: dict = field(default_factory=dict)
    # 基准净值序列(sys_analyser 配置 base.benchmark 时才有;未配置为空表)
    benchmark_portfolio: pd.DataFrame = field(default_factory=pd.DataFrame)
    # 平台运行日志(聚宽式逐日:初始化/开盘前/成交/撤单/收盘结算)+ 策略 print
    run_log: list[str] = field(default_factory=list)
    strategy_prints: list[str] = field(default_factory=list)
    run_log_truncated: bool = False
    # 结构化每日持仓&收益(每日持仓/可用/收盘价/市值/盈亏 + 现金/总资产/当日盈亏)
    daily_holdings: list[dict] = field(default_factory=list)


def run_backtest(
    code: str,
    start: str,
    end: str,
    bundle_path: str | Path | None = None,
    *,
    cash: float | None = None,
    benchmark: str | None = None,
    mod_overrides: dict | None = None,
    strategy_name: str = "platform_strategy",
    timeout: int = 600,
    cancel_event: threading.Event | None = None,
    progress_id: str | None = None,
) -> BacktestResult:
    """校验并执行一次日线回测。

    :param code: 策略源码(RQAlpha 策略,含 init/handle_bar)
    :param start/end: 'YYYY-MM-DD'
    :param bundle_path: RQAlpha bundle 目录(aquant.data.bundle.build_bundle 产物)
    :param mod_overrides: 用户 mod 覆盖(激进值会被 Layer 1 拦截)
    :param progress_id: 进度追踪 id;None 时读当前 ContextVar(由 API 的 X-Progress-Id 注入),
        仍为 None 表示不追踪。追踪时 worker 实时写事件文件,主进程汇总到 registry。
    """
    t0 = time.time()
    from aquant.runner.progress import (
        ProgressReader, current_progress_id, get_registry,
    )

    pid = progress_id or current_progress_id()
    registry = get_registry()
    state = registry.start(pid) if pid else None
    bundle_path = Path(bundle_path or default_bundle_path())
    if not bundle_path.exists() and AUTO_BUILD_BUNDLE:
        # 自动构建:缺失的 bundle 自动下载/构建,不静默失败
        bundle_path = ensure_bundle(bundle_path)

    if not bundle_path.exists():
        raise FileNotFoundError(
            f"数据 bundle 不存在:{bundle_path}。请先构建:python -m aquant.data.build_bundle --help"
        )

    # 空目录是调用方构造的桩(见取消/超时测试),不是 bundle,不跑数据闸门。
    looks_like_bundle = ((bundle_path / "instruments.pk").exists()
                         or (bundle_path / "trading_dates.npy").exists())

    # 数据获取闸门(最高优先级):先尝试把请求区间/标的补齐;拉不到就拒绝回测,
    # 绝不静默使用数据池里的旧数据 —— 回测结果直接关系实盘盈亏。
    # 合成/演示 bundle 默认同样拒绝,测试/演示需显式 AQUANT_ALLOW_SYNTHETIC_BACKTEST=1。
    from aquant.data.extend import (
        DataUnavailableError, ensure_coverage, extract_strategy_oids, verify_request_coverage,
    )

    needed = extract_strategy_oids(code)
    if benchmark and str(benchmark).lower() != "none":
        needed.add(str(benchmark))
    allow_synthetic = os.environ.get("AQUANT_ALLOW_SYNTHETIC_BACKTEST") == "1"
    bundle_extension = None
    if looks_like_bundle:
        try:
            bundle_extension = ensure_coverage(
                bundle_path, start, end, extra_oids=needed, strict=True
            )
            if not allow_synthetic:
                gaps = verify_request_coverage(bundle_path, start, end, needed)
                if gaps:
                    raise DataUnavailableError(
                        "请求数据与数据池不一致,拒绝回测:" + "；".join(gaps)
                    )
        except DataUnavailableError:
            if state:
                registry.finish(pid, "failed", "数据无法获取")
            raise

    # Layer 2 数据闸门:回测前先让数据过质检(视频纪律:"数据不会报错,你得自己查")。
    # 零成交量出现在非停牌日、缺失率 >5% 等一律拒绝执行,不让错误数据进入撮合。
    # AQUANT_SKIP_DATA_QUALITY=1 仅供隔离排查,结果页会据此标记。
    from aquant.data.quality import validate_bundle
    from aquant.data.snapshot import snapshot_info

    quality_report = None
    if os.environ.get("AQUANT_SKIP_DATA_QUALITY") != "1" and looks_like_bundle:
        quality_report = validate_bundle(bundle_path)
        quality_report.raise_if_errors()
    manifest = snapshot_info(bundle_path)

    config = build_run_config(start, end, user_mod_overrides=mod_overrides, cash=cash, benchmark=benchmark)
    config["base"]["data_bundle_path"] = str(bundle_path)
    # 可复现性指纹:config + 冻结快照内容摘要(若有快照)共同参与哈希,
    # 同一指纹 ⇒ 同一配置、同一份数据、同一成本假设;策略代码指纹另行记录。
    fingerprint_source = dict(config)
    if manifest is not None:
        fingerprint_source["_data_snapshot_digest"] = manifest.digest
    config_fingerprint = hashlib.sha256(
        json.dumps(fingerprint_source, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]

    if state:
        state.add("stage", "策略静态校验", data={"stage": "validating", "label": "校验策略代码", "percent": 2})
    verdict = validate_strategy(code, config)
    unsafe_env = os.environ.get("AQUANT_ALLOW_UNSAFE") == "1"
    if verdict.has_error and not unsafe_env:
        if state:
            registry.finish(pid, "failed", "策略校验未通过")
        raise StrategyValidationError(verdict)
    unsafe = verdict.has_error and unsafe_env
    if state:
        state.add("stage", "校验通过,准备数据", data={"stage": "validated", "label": "校验通过", "percent": 5})

    # 区间内交易日总数(供 mod 计算进度百分比);读取失败不影响回测
    total_days: int | None = None
    try:
        import numpy as np

        cal = np.load(bundle_path / "trading_dates.npy")
        s, e = int(start.replace("-", "")), int(end.replace("-", ""))
        total_days = int(((cal >= s) & (cal <= e)).sum()) or None
    except Exception:
        pass

    with tempfile.TemporaryDirectory(prefix="aquant-run-") as tmp:
        tmp_dir = Path(tmp)
        strategy_file = tmp_dir / f"{strategy_name}.py"
        strategy_file.write_text(code, encoding="utf-8")
        result_file = tmp_dir / "result.pkl"
        config["mod"]["sys_analyser"]["output_file"] = str(result_file)

        # 平台日志 mod(聚宽式逐日日志 + 结构化每日持仓):写入临时文件,
        # worker 收尾经哨兵行回传主进程
        log_file = tmp_dir / "run_log.txt"
        holdings_file = tmp_dir / "daily_holdings.json"
        progress_file = tmp_dir / "progress.jsonl" if state else None
        platform_log_cfg = {
            "enabled": True,
            "lib": "aquant.runner.platform_log_mod",
            "log_file": str(log_file),
            "holdings_file": str(holdings_file),
        }
        if progress_file:
            platform_log_cfg["progress_file"] = str(progress_file)
            if total_days:
                platform_log_cfg["total_trading_days"] = total_days
        config.setdefault("mod", {})["platform_log"] = platform_log_cfg
        if progress_file:
            config.setdefault("runner", {})["progress_file"] = str(progress_file)
        cfg_file = tmp_dir / "config.json"
        cfg_file.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

        cmd = [sys.executable, "-m", "aquant.runner._worker", str(strategy_file), str(cfg_file)]
        # stdout/stderr 写临时文件而非 PIPE:轮询期间不读管道,worker 日志量大时
        # 管道缓冲区满会令其阻塞在 pipe_write(表现为回测永不结束)。临时文件无此问题。
        stdout_file = tmp_dir / "worker_stdout.txt"
        stderr_file = tmp_dir / "worker_stderr.txt"
        reader = ProgressReader(progress_file)
        with open(stdout_file, "wb") as out_f, open(stderr_file, "wb") as err_f:
            proc = subprocess.Popen(cmd, stdout=out_f, stderr=err_f)
            try:
                deadline = time.monotonic() + timeout
                while proc.poll() is None:
                    # 汇总 worker 实时写入的进度/日志事件
                    if state:
                        for ev in reader.read_new():
                            state.add(
                                ev.get("type", "log"), ev.get("message", ""),
                                level=ev.get("level", "INFO"), data=ev.get("data"),
                                ts=ev.get("ts"),
                            )
                    if cancel_event is not None and cancel_event.is_set():
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                        if state:
                            registry.finish(pid, "cancelled", "用户终止了回测")
                        raise BacktestCancelled("用户终止了回测")
                    if time.monotonic() >= deadline:
                        proc.kill()
                        proc.wait()
                        if state:
                            registry.finish(pid, "failed", f"回测超时({timeout}s)")
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    time.sleep(0.05)
            except BaseException:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                if state and state.status == "running":
                    registry.finish(pid, "failed", "回测进程异常退出")
                raise
        # 读取进程退出前写入的最后一批事件(完成/错误阶段)
        if state:
            for ev in reader.read_new():
                state.add(
                    ev.get("type", "log"), ev.get("message", ""),
                    level=ev.get("level", "INFO"), data=ev.get("data"),
                    ts=ev.get("ts"),
                )
        stdout = stdout_file.read_text(encoding="utf-8", errors="replace")
        stderr = stderr_file.read_text(encoding="utf-8", errors="replace")
        if proc.returncode != 0 or not result_file.exists():
            stderr_tail = "\n".join((stderr or "").strip().splitlines()[-25:])
            if state:
                registry.finish(pid, "failed", stderr_tail[-500:] or "回测进程失败")
            raise BacktestExecutionError(proc.returncode, stderr_tail)
        if state:
            state.add("stage", "进度汇总完成", data={"stage": "done", "label": "回测完成", "percent": 100})
            registry.finish(pid, "completed")

        with open(result_file, "rb") as f:
            raw = pickle.load(f)

        daily_holdings = []
        for line in (stdout or "").splitlines():
            if line.startswith(_worker.RUN_META_SENTINEL):
                try:
                    meta = json.loads(line[len(_worker.RUN_META_SENTINEL):])
                    run_log = meta.get("run_log") or []
                    strategy_prints = meta.get("strategy_prints") or []
                    daily_holdings = meta.get("daily_holdings") or []
                except Exception:
                    pass
                break
        run_log_truncated = len(run_log) > 2000 or len(strategy_prints) > 500
        run_log = run_log[-2000:]
        strategy_prints = strategy_prints[-500:]
        daily_holdings = daily_holdings[-1000:]

    summary = dict(raw.get("summary", {}))
    portfolio = _normalize_portfolio(raw.get("portfolio"))

    # 最终防线:RQAlpha 会把请求区间静默裁剪到 bundle 实际数据范围,
    # 因此必须核对"实际跑到的日期"而不是只相信请求参数。
    if looks_like_bundle and not allow_synthetic and not portfolio.empty:
        import numpy as np

        try:
            cal = np.load(bundle_path / "trading_dates.npy")
            wanted = [int(v) for v in cal if int(v) <= int(end.replace("-", ""))]
            expected = max(wanted) if wanted else None
        except Exception:
            expected = None
        if expected is not None:
            try:
                actual = int(str(portfolio.index.max())[:10].replace("-", ""))
            except (TypeError, ValueError):
                actual = 0
            if actual < expected:
                if state:
                    registry.finish(pid, "failed", "实际回测区间不足")
                raise DataUnavailableError(
                    f"引擎实际只回测到 {actual:08d},请求的结束日 {end} 没有行情数据; "
                    "本次结果已拒绝,不使用旧数据替代。"
                )
    # 基准净值(sys_analyser 配置 base.benchmark 时输出 benchmark_portfolio:
    # index=date, column=unit_net_value);未配置时保持空表
    benchmark_portfolio = _normalize_portfolio(raw.get("benchmark_portfolio"))
    trades = raw.get("trades", [])

    if unsafe:
        summary["unsafe_run"] = True
        verdict = Verdict(
            verdict.findings
            + (
                Finding(
                    RuleId.INJECTED_DEFAULT,
                    Severity.INFO,
                    "本次运行带 unsafe 标记:校验存在 error 但被 AQUANT_ALLOW_UNSAFE 豁免,"
                    "结果仅供研究对比,严禁用于任何实盘决策。",
                ),
            )
        )
    return BacktestResult(
        summary=summary,
        portfolio=portfolio,
        trades=trades,
        verdict=verdict,
        start=start,
        end=end,
        unsafe=unsafe,
        elapsed_seconds=round(time.time() - t0, 2),
        config_used=config,
        config_fingerprint=config_fingerprint,
        strategy_fingerprint=hashlib.sha256(code.encode("utf-8")).hexdigest()[:16],
        data_snapshot=manifest.name if manifest else "",
        data_digest=manifest.digest if manifest else "",
        data_quality=(quality_report.to_dict() if quality_report is not None
                      else {"ok": True, "skipped": True}),
        bundle_extension=bundle_extension or {},
        benchmark_portfolio=benchmark_portfolio,
        run_log=run_log,
        strategy_prints=strategy_prints,
        run_log_truncated=run_log_truncated,
        daily_holdings=daily_holdings,
    )


def _normalize_portfolio(raw: object) -> pd.DataFrame:
    if isinstance(raw, pd.DataFrame):
        return raw
    if isinstance(raw, list):
        df = pd.DataFrame(raw)
        if "date" in df.columns:
            df["date"] = pd.to_datetime(df["date"].astype(str))
            df = df.set_index("date")
        return df
    return pd.DataFrame()


def key_metrics(result: BacktestResult) -> dict:
    """提取报告常用的核心指标(取自 sys_analyser summary,口径与 RQAlpha 一致)。

    rqalpha 6.5.0 的 summary 不含 total_commission/total_tax/trading_days,
    这三项从成交明细(trades:DataFrame 或 Trade 对象列表)与净值序列推导,
    新旧版本兼容。
    """
    s = result.summary

    def _sum_cost(attr: str, key: str) -> float:
        v = s.get(key)
        if v is not None:
            return float(v)
        if isinstance(result.trades, pd.DataFrame):
            if attr in result.trades.columns:
                return round(float(result.trades[attr].sum()), 2)
            if "transaction_cost" in result.trades.columns:
                return round(float(result.trades["transaction_cost"].sum()), 2)
            return 0.0
        return round(sum(float(getattr(t, attr, 0) or 0) for t in result.trades), 2)

    trading_days = s.get("trading_days")
    if trading_days is None:
        trading_days = len(result.portfolio)
    return {
        "start": result.start,
        "end": result.end,
        "total_returns": s.get("total_returns"),
        "annualized_returns": s.get("annualized_returns"),
        "benchmark_total_returns": s.get("benchmark_total_returns"),
        "sharpe": s.get("sharpe"),
        "max_drawdown": s.get("max_drawdown"),
        "volatility": s.get("volatility"),
        "alpha": s.get("alpha"),
        "beta": s.get("beta"),
        "turnover": s.get("turnover"),
        "win_rate": s.get("win_rate"),
        "total_commission": _sum_cost("commission", "total_commission"),
        "total_tax": _sum_cost("tax", "total_tax"),
        "trading_days": trading_days,
        "unsafe": result.unsafe,
        "elapsed_seconds": result.elapsed_seconds,
    }
