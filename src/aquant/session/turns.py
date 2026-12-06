"""会话一轮对话的核心流程(REST /api/sessions/{sid}/turns 与 MCP direct 模式共用)。

记录用户消息 → Agent 修改当前策略(首轮无既有策略时从零生成)→ 校验 → 回测 →
落为新版本并记录 Agent 消息。本层只做领域编排,不关心 HTTP:会话不存在抛
KeyError、空文本抛 EmptyTurnText(ValueError 子类)、bundle 缺失抛 FileNotFoundError、
LLM 故障抛 LLMAPIError,由调用方(REST / direct)各自映射为状态码。

采纳条件是「校验通过」而非「指标更优」——用户意图优先,好坏交给回测与版本对比,
历史版本永不删除。
"""

from __future__ import annotations

from typing import Any, Callable

from aquant.agents.conversation import run_edit_turn
from aquant.agents.llm import UsageTrackedLLM
from aquant.agents.orchestrator import run_conversation
from aquant.verify.attribution import compact_attribution


class EmptyTurnText(ValueError):
    """本轮对话文本为空(ValueError 子类:调用方可精确映射为 422,不误伤其它 ValueError)。"""


def session_metrics_summary(metrics: dict[str, Any] | None) -> str:
    """Agent 回复末尾的指标摘要行(年化 / 夏普 / 回撤)。"""
    if not metrics:
        return "未取得回测指标。"
    parts = []
    for key, label in (("annualized_returns", "年化"), ("sharpe", "夏普"), ("max_drawdown", "回撤")):
        value = metrics.get(key)
        if isinstance(value, (int, float)):
            parts.append(f"{label} {value:.4f}")
    return " / ".join(parts) or "回测已完成。"


def run_session_turn(
    store: Any,
    sid: str,
    text: str,
    *,
    llm: Any,
    make_runner: Callable[[], Any] | None,
    experience: Any = None,
    resolve_benchmark: Callable[[str | None], str | None],
    benchmark_label_of: Callable[[str | None], str],
    backtest: bool = True,
) -> dict[str, Any]:
    """执行一轮会话对话并落盘,返回与 /api/chat 同构的结果(另含 version_id / session)。

    :param llm: 平台 LLM(任意 LLMClient);本函数内包一层用量统计,结果带 llm_usage。
    :param make_runner: 回测执行器工厂;backtest=True 且提供时才调用(缺省/None = 只改码不回测)。
    :param resolve_benchmark / benchmark_label_of: 基准参数解析与图例名(由 API 层注入,
        避免本层依赖 aquant.api)。
    :raises KeyError: 会话不存在;EmptyTurnText: text 为空。
    """
    session = store.get(sid)
    if session is None:
        raise KeyError(sid)
    text = str(text or "").strip()
    if not text:
        raise EmptyTurnText("本轮对话要求(text)不能为空。")

    current = store.current(sid)
    history = store.get_turns(sid)
    store.add_turn(sid, role="user", text=text)

    tracked = UsageTrackedLLM(llm)
    runner = make_runner() if (backtest and make_runner is not None) else None
    session_benchmark = resolve_benchmark(session.get("benchmark"))
    # 基准/标的白名单校验由 adapter 的标自适应接管
    if current is None:
        # 首轮无既有策略:走既有从零生成管线(自带 review)。
        outcome = run_conversation(
            text, session["start"], session["end"],
            llm=tracked, runner=runner, experience=experience,
            cash=session.get("cash"), benchmark=session_benchmark,
        )
        outcome.setdefault("analysis", "首轮由 Agent 根据需求生成初始策略。")
    else:
        outcome = run_edit_turn(
            text, current["code"], history, session["start"], session["end"],
            llm=tracked, runner=runner, experience=experience,
            metrics=current.get("metrics"),
            # 当前版本最近一次回测的归因:让改码知道亏损集中在哪里(没有则不注入)
            last_attribution=(current.get("backtest") or {}).get("attribution"),
            cash=session.get("cash"), benchmark=session_benchmark, backtest=backtest,
        )
    outcome["benchmark"] = session_benchmark
    outcome["benchmark_label"] = benchmark_label_of(session_benchmark)
    outcome["llm_usage"] = tracked.summary()

    version_id = None
    if outcome.get("ok") and outcome.get("code"):
        version = store.add_version(
            sid,
            code=outcome["code"],
            source="agent",
            message=text,
            analysis=outcome.get("analysis") or "",
            metrics=outcome.get("metrics"),
            verdict=outcome.get("verdict"),
            backtest={
                "steps": outcome.get("steps"),
                "portfolio_series": outcome.get("portfolio_series"),
                "benchmark_series": outcome.get("benchmark_series"),
                "trades": outcome.get("trades"),
                "run_log": outcome.get("run_log"),
                "daily_holdings": outcome.get("daily_holdings"),
                "benchmark": outcome.get("benchmark"),
                "benchmark_label": outcome.get("benchmark_label"),
                "report": outcome.get("report"),
                # 精简版归因落盘:下一轮改码 prompt 据此知道"亏损集中在哪里"
                "attribution": compact_attribution(outcome.get("attribution")),
            },
        )
        version_id = version["id"]
        reply = outcome.get("analysis") or "已按需求修改策略。"
        reply = f"{reply}\n{session_metrics_summary(outcome.get('metrics'))}"
    else:
        reply = f"本轮未采纳修改:{outcome.get('error') or '校验未通过'}"
    store.add_turn(
        sid, role="agent", text=reply, version_id=version_id,
        result={
            "ok": outcome.get("ok"), "rejected": outcome.get("rejected"),
            "steps": outcome.get("steps"), "metrics": outcome.get("metrics"),
            "portfolio_series": outcome.get("portfolio_series"),
            "benchmark_series": outcome.get("benchmark_series"),
            "trades": outcome.get("trades"),
            "benchmark": outcome.get("benchmark"),
            "benchmark_label": outcome.get("benchmark_label"),
            "verdict": outcome.get("verdict"), "error": outcome.get("error"),
            # 精简归因:重新打开会话时前端据此展示该轮的回撤区间 / 最差交易
            "attribution": compact_attribution(outcome.get("attribution")),
        },
    )
    outcome["version_id"] = version_id
    outcome["session"] = store.get(sid)
    return outcome
