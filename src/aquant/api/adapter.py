"""真实回测 Runner 适配器。

职责:把 ``aquant.runner.run_backtest`` 适配为 agents 层 ``Runner`` Protocol。
延迟导入:模块加载时不 import aquant.runner,只有真正执行回测时才引入,
保证无 RQAlpha 运行环境的场景(纯校验/前端联调)也能加载 API 与 Agent 管线
(ADR 5:agents 层与回测层解耦)。
"""

from __future__ import annotations

from typing import Any

import pandas as pd



class RealRunnerAdapter:
    """aquant.runner.run_backtest 的 Runner Protocol 适配器。

    额外职责:把 BacktestResult 归一化为 Runner Protocol 的 dict 形态,
    summary 用 key_metrics(含 6.5.0 缺失的成本/天数推导项),
    让 agents 层无需感知 rqalpha 版本差异。

    运行时崩溃不抛异常,归一化为 ``execution_error`` 键(错误文本尾部),
    供编排器的"生成-执行自愈闭环"把错误回馈给 LLM 修正
    (FileNotFoundError 属环境问题,仍向上抛给 API 转 400 指引)。
    """

    name = "real_runner"

    def run(self, code: str, start: str, end: str, **kw: Any) -> Any:
        """延迟导入并执行真实回测。

        数据覆盖/获取门禁统一放在 ``run_backtest`` 最底层,所有入口(REST、后台任务、
        verify、CLI、MCP)行为一致:拉不到请求区间/标的的数据就拒绝回测,
        绝不静默退回旧数据池。这里只做结果归一化与执行错误映射。
        """
        from aquant.runner.backtest import BacktestExecutionError, key_metrics, run_backtest  # 延迟导入,保持解耦

        def failed(exc: Exception, data_error: bool = False) -> dict[str, Any]:
            return {
                "summary": None,
                "portfolio": None,
                "benchmark_portfolio": pd.DataFrame(),
                "trades": [],
                "verdict": None,
                "unsafe": False,
                "execution_error": str(exc),
                "data_error": (f"{exc}。回测已拒绝,未使用数据池旧数据。" if data_error else ""),
                "bundle_extension": None,
                "data_snapshot": "", "data_digest": "", "data_quality": {},
                "run_log": [],
                "strategy_prints": [],
                "daily_holdings": [],
            }

        try:
            result = run_backtest(code, start, end, **kw)
        except BacktestExecutionError as exc:
            return failed(exc)
        except Exception as exc:  # noqa: BLE001 - 数据获取失败必须可读地拒绝
            from aquant.data.extend import DataUnavailableError, InstrumentUnavailableError
            if isinstance(exc, (DataUnavailableError, InstrumentUnavailableError)):
                return failed(exc, data_error=True)
            raise
        return {
            "summary": key_metrics(result),
            "portfolio": result.portfolio,
            "benchmark_portfolio": result.benchmark_portfolio,
            "trades": result.trades,
            "verdict": result.verdict,
            "unsafe": result.unsafe,
            "bundle_extension": result.bundle_extension,
            "data_snapshot": result.data_snapshot,
            "data_digest": result.data_digest,
            "data_quality": result.data_quality,
            "config_fingerprint": result.config_fingerprint,
            "strategy_fingerprint": result.strategy_fingerprint,
            "run_log": result.run_log,
            "strategy_prints": result.strategy_prints,
            "daily_holdings": result.daily_holdings,
        }
