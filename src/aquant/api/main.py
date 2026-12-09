"""AQ-Platform FastAPI 入口。

端点(docs/design.md 第 3 节"Agent 网页平台"):
- GET  /api/health   服务健康与版本(不过闸门,仅布尔状态);
- GET  /api/health/data   回测数据就绪度(bundle 范围 / 标的数 / 距最近交易日);
- POST /api/validate 策略代码(可选区间)→ Layer 1 Verdict;
- POST /api/chat     对话式编排:edit → validate → backtest → review → report。

依赖注入约定(便于测试替换):
- app.state.llm    为 None 时按环境变量构造(make_llm),测试可直接注入 DeterministicLLM/FakeLLM;
- app.state.runner 为 None 时默认 RealRunnerAdapter(真实回测,需要 bundle 存在),
  测试可注入 stub。bundle 缺失时 /api/chat 返回 400 与构建指引,而不是 500。

aquant.runner 的 StrategyValidationError 在此层映射为 422 + verdict
(延迟导入注册,保持模块加载时不与 aquant.runner 耦合)。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from aquant import __version__
from aquant.agents.backtest_agent import BacktestAgent
from aquant.agents.llm import LLMAPIError, LLMClient, UsageTrackedLLM, make_llm
from aquant.agents.orchestrator import run_conversation
from aquant.agents.validation_agent import ValidationAgent
from aquant.api.adapter import RealRunnerAdapter
from aquant.api.token_gate import require_mcp_token
from aquant.config.schema import build_run_config
from aquant.config.llm_settings import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_TEMPERATURE,
    DEFAULT_TIMEOUT,
    LLMConfig,
    LLMConfigError,
)
# 追加式导入(不改动既有行):default_bundle_path 供 /api/arena 的 bundle 预检
from aquant.config.schema import default_bundle_path
from aquant.data.instruments import benchmark_exists, benchmark_label
from aquant.validation.findings import Verdict
from aquant.api.data_admin import router as data_admin_router
from aquant.api.data_quality_api import router as data_quality_router
from aquant.api.investment import router as investment_router
from aquant.session.turns import session_metrics_summary as _session_metrics_summary
from aquant.config.envfile import load_env_file
from aquant.verify.arena import run_arena

# 可选的 .env(当前目录或仓库根目录;AQUANT_ENV_FILE 可显式指定)—— 只补不覆盖,
# 必须在任何读取环境变量的逻辑执行之前完成。文件不存在时无副作用。
load_env_file()

app = FastAPI(title="AQ-Platform API", version=__version__)
app.include_router(data_admin_router)
app.include_router(data_quality_router)
app.include_router(investment_router)


@app.middleware("http")
async def _progress_id_middleware(request: Request, call_next):
    """把 X-Progress-Id 请求头写入 ContextVar,供任意回测入口的 run_backtest 读取。

    前端发起回测请求时生成 id 并携带此头,即可用 GET /api/progress/{id}?since=N
    实时跟踪进度与日志(无需改每个端点的签名)。
    """
    from aquant.runner.progress import (
        PROGRESS_HEADER, reset_progress_id, set_progress_id,
    )

    token = set_progress_id(request.headers.get(PROGRESS_HEADER) or None)
    try:
        return await call_next(request)
    finally:
        reset_progress_id(token)

# 依赖注入挂载点:测试可整体替换;为 None 时按需惰性构造
# (llm: LLMClient;runner: agents.backtest_agent.Runner)
app.state.llm = None
app.state.runner = None
app.state.backtest_jobs = None

BUNDLE_GUIDANCE = (
    "回测数据 bundle 不存在,无法执行真实回测。"
    "请先通过 aquant.data 模块构建 RQAlpha bundle(真实价 + ex_cum_factor 复权因子),"
    "或用环境变量 AQUANT_BUNDLE_PATH 指向已有 bundle 目录(默认 ~/.aquant/bundle),"
    "构建完成后重新调用 /api/chat。"
)

# 平台默认 A 股基准:上证指数(indexes.h5 恒存在的 fallback oid,注入真实行情后
# 即为真实上证指数;无真实数据的历史 bundle 中为成分股等权合成基准,响应会如实标注)。
DEFAULT_BENCHMARK_OID = "000001.XSHG"

_BENCHMARK_LABELS = {
    "000001.XSHG": "上证指数",
    "000300.XSHG": "沪深300",
    "000905.XSHG": "中证500",
    "399006.XSHE": "创业板指",
}


def _resolve_benchmark(raw: str | None) -> str | None:
    """解析请求的基准参数:None/'' → 平台默认上证指数;'none' → 不设基准;其余原样。"""
    if raw is None:
        return DEFAULT_BENCHMARK_OID
    text = str(raw).strip()
    if not text or text.lower() == "none":
        return None
    return text


def _benchmark_label_of(oid: str | None) -> str:
    """基准图例名:指数内置映射 → bundle 合约名 → 回退裸 oid。"""
    return benchmark_label(oid, default_bundle_path())


def _benchmark_check_or_400(benchmark: str | None):
    """基准 oid 预校验(仅 /api/verify 与 /api/arena 使用:这两条链路不经 adapter
    标自适应;/api/backtest、/api/chat 与会话端点由 adapter 自动在线获取缺失标的)。

    :returns: None(合法或未设基准)或 JSONResponse(400)
    """
    if benchmark and not benchmark_exists(benchmark, default_bundle_path()):
        return JSONResponse(
            status_code=400,
            content={
                "detail": (
                    f"基准合约 {benchmark} 不在当前数据 bundle 中,无法作为基准。"
                    "请改用上证指数(000001.XSHG)、沪深300(000300.XSHG)或 bundle 内任意标的"
                    "(可用 /api/kline 的可用合约提示,或查看编写指南标的池)。"
                ),
                "reason": f"unknown benchmark oid: {benchmark}",
            },
        )
    return None


def _benchmark_meta() -> dict[str, Any]:
    """读取当前 bundle 的基准元数据(benchmark_meta.json,由 scripts/add_benchmark_index.py 写入)。

    用于向响应如实标注基准数据是真实指数(sources 非空)还是合成等权基准。
    """
    from pathlib import Path

    meta_file = Path(default_bundle_path()) / "benchmark_meta.json"
    try:
        import json

        return json.loads(meta_file.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _get_llm(request: Request) -> LLMClient:
    """LLM 依赖:优先取 app.state.llm(测试注入),否则按环境变量惰性构造。"""
    if getattr(request.app.state, "llm", None) is None:
        request.app.state.llm = make_llm()
    return request.app.state.llm


def _compact_attribution(attribution: dict[str, Any] | None) -> dict[str, Any] | None:
    """归因结果的精简版(随会话版本落盘,控制体积)。"""
    from aquant.verify.attribution import compact_attribution

    return compact_attribution(attribution)


def _get_runner(request: Request) -> Any:
    """Runner 依赖:优先取 app.state.runner(测试注入),否则用真实适配器。"""
    if getattr(request.app.state, "runner", None) is None:
        request.app.state.runner = RealRunnerAdapter()
    return request.app.state.runner


# ---------------------------------------------------------------------------
# 可选 MCP token 闸门已抽至 aquant.api.token_gate(docs/design.md §1.3
# tick-stock-panel scope 门禁采纳项的完整版):
# - 多 token:AQUANT_MCP_TOKENS(JSON,scope/name/rpm 按 token 配置)优先,
#   AQUANT_MCP_TOKEN 单 token 向后兼容(=readwrite);都未设置 → 闸门关闭
#   (本机开放模式,现状行为);
# - scope 规则表 SCOPE_ROUTES 两档:readonly 仅 /api/validate、readwrite 全部;
# - 每 token 滑动窗口限流(RPM,默认 60,可按 token 覆盖),超限 429。
# 各端点按需声明所需最低档位:validate 只读即可,写操作端点 readwrite。
# ---------------------------------------------------------------------------


class ValidateRequest(BaseModel):
    """/api/validate 请求体:code 必填;start/end 同时提供时做含配置的完整校验。"""

    code: str = Field(min_length=1, description="RQAlpha 策略源码")
    start: str | None = Field(default=None, description="回测起始日 YYYY-MM-DD")
    end: str | None = Field(default=None, description="回测结束日 YYYY-MM-DD")


class ChatRequest(BaseModel):
    """/api/chat 请求体:自然语言需求 + 回测区间。"""

    text: str = Field(min_length=1, description="策略需求描述")
    start: str = Field(description="回测起始日 YYYY-MM-DD")
    end: str = Field(description="回测结束日 YYYY-MM-DD")
    benchmark: str | None = Field(
        default=None,
        description="基准指数 oid;None=平台默认(上证指数),'none'=不设基准",
    )


class BacktestRequest(BaseModel):
    """/api/backtest 请求体:已就绪的策略代码 + 回测区间。"""

    code: str = Field(min_length=1, description="RQAlpha 策略源码")
    start: str = Field(description="回测起始日 YYYY-MM-DD")
    end: str = Field(description="回测结束日 YYYY-MM-DD")
    cash: float | None = Field(default=None, description="初始资金,缺省用平台默认")
    benchmark: str | None = Field(
        default=None,
        description="基准指数 oid;None=平台默认(上证指数),'none'=不设基准",
    )
    overrides: dict | None = Field(
        default=None,
        description=(
            "用户自选回测参数覆盖(dict[str, dict],形如 "
            '{"sys_simulation": {"slippage": 0.005}}):'
            "更保守的值放行,激进值(如零滑点)被 Layer 1 校验拒绝(422)"
        ),
    )


@app.get("/api/health")
def health() -> dict[str, Any]:
    """健康检查(唯一不过 token 闸门的端点):版本 + 各项就绪布尔状态。

    附带当前/支持的 RQAlpha 版本,升级前后一眼可核对;只输出布尔状态与版本号,
    不含 bundle 路径、模型名等环境细节(那些在 /api/health/data,需 readonly 档)。
    """
    from aquant.config.health import service_health

    return service_health()


@app.get("/api/health/data", dependencies=[Depends(require_mcp_token(scope="readonly"))])
def health_data() -> dict[str, Any]:
    """回测数据就绪度:bundle 是否可用、交易日历范围与天数、标的数、距最近交易日的差距。

    只读,不触发任何在线拉取或 bundle 重建;新鲜度为近似判断(跳过周末,不含交易所
    节假日)。实现在 aquant.config.health(MCP platform_health 共用)。
    """
    from aquant.config.health import data_health

    return data_health()


@app.post("/api/validate", dependencies=[Depends(require_mcp_token(scope="readonly"))])
def validate(req: ValidateRequest) -> dict[str, Any]:
    """Layer 1 校验:返回 Verdict dict + 中文摘要(校验不通过也是 200,passed=False)。"""
    run_config = None
    if req.start and req.end:
        run_config = build_run_config(req.start, req.end)
    agent = ValidationAgent()
    verdict = agent.validate(req.code, run_config)
    payload = verdict.to_dict()
    payload["summary"] = agent.summarize(verdict)
    return payload


@app.post("/api/chat", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def chat(req: ChatRequest, request: Request) -> dict[str, Any]:
    """对话式编排管线;生成/校验被拒为 200 内的结构化结果,bundle 缺失返回 400 指引。

    经验库:每次对话(成功或生成失败)自动记录;生成时检索相似案例注入
    prompt(复盘-反思-优化闭环,见 docs/design.md §1.2)。store 挂在
    app.state 上可被测试整体替换。
    """
    benchmark = _resolve_benchmark(req.benchmark)
    # 基准/标的白名单校验由 adapter 的标自适应接管(bundle 缺失时自动在线获取)
    store = getattr(request.app.state, "experience", None)
    if store is None:
        from aquant.agents.experience import ExperienceStore

        store = ExperienceStore()
        request.app.state.experience = store
    try:
        tracked = UsageTrackedLLM(_get_llm(request))  # 统计本次请求的 LLM 调用与 token
        outcome = run_conversation(
            req.text,
            req.start,
            req.end,
            llm=tracked,
            runner=_get_runner(request),
            experience=store,
            benchmark=benchmark,
        )
        outcome["benchmark"] = benchmark
        outcome["benchmark_label"] = _benchmark_label_of(benchmark)
        outcome["llm_usage"] = tracked.summary()
        return outcome
    except FileNotFoundError as exc:
        # 真实回测需要 bundle;缺失属于用户可修复的环境问题,给 400 + 指引而非 500
        return JSONResponse(status_code=400, content={"detail": BUNDLE_GUIDANCE, "reason": str(exc)})
    except LLMAPIError as exc:
        # LLM 网络故障(超时/断连/限流)是外部依赖问题,502 + 中文指引而非 500
        return JSONResponse(status_code=502, content={"detail": "LLM 服务暂时不可用,请稍后重试。", "reason": str(exc)})



def _data_provenance() -> dict[str, Any]:
    """回测结果的数据出处:真实/合成、新鲜度、执行口径提醒。

    这些字段跟随结果一起返回,让"年化 38%"旁边始终能看到它建立在什么数据上。
    """
    from aquant.config.health import data_health

    health = data_health()
    real = bool(health.get("real_market_data"))
    return {
        "real_market_data": real,
        "data_source_label": "真实行情" if real else "合成/演示数据(不可用于实盘决策)",
        "data_fresh": health.get("fresh"),
        "data_days_behind": health.get("days_behind"),
        "data_end": health.get("end"),
        "execution_caveats": [
            "日线 current_bar 按当日收盘价撮合,比实盘收盘后下单更乐观",
            "open_auction 次日开盘成交,但集合竞价不计滑点(实盘会有冲击成本)",
            "涨跌停/成交量/T+1/印花税按平台保守口径模拟,不能替代真实盘口",
        ],
    }


def _execution_error_detail(exec_error: Any) -> str:
    """运行时崩溃 → 面向用户的可读 detail(附带原始错误末行,外部 agent 可据此自纠)。"""
    import re

    raw = str(exec_error)
    m = re.search(r"There is no data between ([\d-]+) and ([\d-]+)", raw)
    if m:
        return (
            f"回测区间 {m.group(1)} ~ {m.group(2)} 无法获取行情数据:数据补齐失败,回测已拒绝。"
            "请检查数据源是否可用、bundle 是否覆盖该区间,或改用真实行情 bundle 重建; "
            "不会使用旧数据池数据代替。"
        )
    tail = raw.strip().splitlines()[-1] if raw.strip() else ""
    return (
        "策略通过静态校验,但回测执行阶段崩溃。"
        "常见原因:history_bars 单字段请求(如 fields='close')返回一维 ndarray,"
        "直接参与运算即可,不要再按字段名取列(多字段请求才返回结构化数组);"
        "下单前判断数组长度;检查标的当日是否停牌。"
        + (f"原始错误:{tail[:160]}" if tail else "")
    )


@app.post("/api/backtest", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def backtest(req: BacktestRequest, request: Request) -> dict[str, Any]:
    """直接回测已就绪的策略代码:Layer 1 校验是硬门禁,不过即 422;bundle 缺失 400。

    手动模式(用户自选参数):可选 overrides 原样并入 run 配置交给既有 Layer 1
    把关——更保守的值(如更高滑点)放行,激进值(如零滑点)422 拒绝,零新逻辑。
    响应附带策略净值序列(portfolio_series)与基准净值序列(benchmark_series),
    供前端绘制"策略 vs A股基准"收益图。
    """
    benchmark = _resolve_benchmark(req.benchmark)
    # 基准/标的白名单校验由 adapter 的标自适应接管(bundle 缺失时自动在线获取)
    # 校验配置:overrides 并入后交 Layer 1 lint(激进值在此被拦)
    run_config = build_run_config(
        req.start, req.end, cash=req.cash, benchmark=benchmark,
        user_mod_overrides=req.overrides,
    )
    agent = BacktestAgent(runner=_get_runner(request))
    try:
        # 执行配置:cash / overrides / benchmark 都需透传给 runner(run_config 仅
        # 用于校验,BacktestAgent.execute 不会自动从中提取执行参数)。
        exec_kw: dict[str, Any] = {}
        if req.overrides:
            exec_kw["mod_overrides"] = req.overrides
        if req.cash is not None:
            exec_kw["cash"] = req.cash
        if benchmark:
            exec_kw["benchmark"] = benchmark
        outcome = agent.execute(req.code, req.start, req.end, run_config=run_config, **exec_kw)
    except FileNotFoundError as exc:
        return JSONResponse(status_code=400, content={"detail": BUNDLE_GUIDANCE, "reason": str(exc)})
    verdict: Verdict = outcome["verdict"]
    if outcome.get("rejected"):
        payload = verdict.to_dict()
        payload["summary"] = ValidationAgent().summarize(verdict)
        return JSONResponse(
            status_code=422,
            content={"detail": "策略校验未通过,拒绝执行回测。", "verdict": payload},
        )
    result = outcome["result"]
    summary = result["summary"] if isinstance(result, dict) else getattr(result, "summary", {})
    trades = result["trades"] if isinstance(result, dict) else getattr(result, "trades", [])
    # trades 可能是 DataFrame(6.5.0 成交明细)或列表;DataFrame 对 `or` 求真值会抛错
    trades_count = len(trades) if hasattr(trades, "__len__") else 0
    # 运行时崩溃透出:静态校验通过但撮合阶段崩溃(如 history_bars 单字段请求返回一维
    # ndarray 还按字段名取列)。把错误文本返回给调用方(外部 agent 据此自纠),
    # 否则 metrics=null 而外部 agent 无从得知原因。
    exec_error = result.get("execution_error") if isinstance(result, dict) else getattr(result, "execution_error", None)
    if exec_error:
        data_error = (result.get("data_error") if isinstance(result, dict)
                      else getattr(result, "data_error", None))
        # 数据获取失败不是策略 bug:直接把中文原因给用户,不让自愈闭环去改代码
        detail = data_error or _execution_error_detail(exec_error)
        return JSONResponse(
            status_code=422,
            content={
                "detail": detail,
                "execution_error": str(exec_error)[-2000:],
                "data_error": result.get("data_error") if isinstance(result, dict) else None,
            },
        )
    # 净值序列(策略 vs 基准)+ 成交明细(图上买卖标记):非关键路径,失败降级空值
    from aquant.agents.orchestrator import (
        _extract_attribution,
        _extract_benchmark_series,
        _extract_daily_holdings,
        _extract_portfolio_series,
        _extract_run_log,
        _extract_trades,
    )

    return {
        "passed": True,
        "verdict": verdict.to_dict(),
        "metrics": summary,
        "trades_count": trades_count,
        "portfolio_series": _extract_portfolio_series(result),
        "benchmark_series": _extract_benchmark_series(result),
        "trades": _extract_trades(result),
        # 归因(最差回撤区间 / 最差交易 / 月度收益 / 分标的盈亏,确定性计算)
        "attribution": _extract_attribution(result),
        # /api/backtest 面向回测页(日志面板可回看全量),上限放宽到 2000 行
        "run_log": _extract_run_log(result, max_lines=2000),
        "daily_holdings": _extract_daily_holdings(result, max_days=1000)
        if isinstance(result, dict) else [],
        "bundle_extension": result.get("bundle_extension") if isinstance(result, dict) else None,
        # 数据可复现性:冻结快照 + 回测前质检报告(错误已由 runner 硬闸门拦截)
        "data_snapshot": result.get("data_snapshot") if isinstance(result, dict)
        else getattr(result, "data_snapshot", ""),
        "data_digest": result.get("data_digest") if isinstance(result, dict)
        else getattr(result, "data_digest", ""),
        "data_quality": result.get("data_quality") if isinstance(result, dict)
        else getattr(result, "data_quality", {}),
        **_data_provenance(),
        "benchmark": benchmark,
        "benchmark_label": _benchmark_label_of(benchmark),
    }


# ---------------------------------------------------------------------------
# 后台回测任务:提交后立即返回 job_id,可查询进度/结果、可终止运行中任务。
# ---------------------------------------------------------------------------
def _get_backtest_jobs(request: Request):
    if getattr(request.app.state, "backtest_jobs", None) is None:
        from aquant.runner.backtest_jobs import BacktestJobManager

        request.app.state.backtest_jobs = BacktestJobManager(
            # 结果在任务完成时即定型为 API 响应结构,落盘后重启读到的详情完全一致
            result_payload_fn=lambda req, res: _job_result_payload(res, req),
        )
    return request.app.state.backtest_jobs


def _run_backtest_job(payload: dict[str, Any], cancel_event):
    from aquant.runner.backtest import run_backtest

    benchmark = _resolve_benchmark(payload.get("benchmark"))
    kw: dict[str, Any] = {}
    if payload.get("overrides"):
        kw["mod_overrides"] = payload["overrides"]
    if payload.get("cash") is not None:
        kw["cash"] = payload["cash"]
    if benchmark:
        kw["benchmark"] = benchmark
    return run_backtest(
        payload["code"], payload["start"], payload["end"],
        strategy_name=payload.get("strategy_name") or "platform_strategy",
        cancel_event=cancel_event,
        progress_id=payload.get("_progress_id"),
        **kw,
    )


def _job_result_payload(result: Any, request_payload: dict[str, Any]) -> dict[str, Any]:
    from aquant.agents.orchestrator import (
        _extract_attribution,
        _extract_benchmark_series,
        _extract_daily_holdings,
        _extract_portfolio_series,
        _extract_run_log,
        _extract_trades,
    )

    from aquant.verify.tracking import build_tracking_checklist

    verdict = getattr(result, "verdict", None)
    trades = _extract_trades(result)
    benchmark = request_payload.get("benchmark")
    metrics = (
        getattr(result, "summary", {}) if not isinstance(result, dict)
        else result.get("summary", {})
    )
    attr = _extract_attribution(result)
    tracking = build_tracking_checklist(
        metrics,
        trades=trades,
        attribution=attr,
        robustness=result.get("robustness") if isinstance(result, dict) else None,
        forward=result.get("forward", {}) if isinstance(result, dict) else {},
    )
    return {
        "passed": True,
        "verdict": verdict.to_dict() if hasattr(verdict, "to_dict") else verdict,
        "metrics": metrics,
        "trades_count": len(trades) if hasattr(trades, "__len__") else 0,
        "portfolio_series": _extract_portfolio_series(result),
        "benchmark_series": _extract_benchmark_series(result),
        "trades": trades,
        "attribution": attr,
        "tracking": tracking,
        "run_log": _extract_run_log(result, max_lines=2000),
        "daily_holdings": _extract_daily_holdings(result, max_days=1000),
        "bundle_extension": getattr(result, "bundle_extension", None),
        "data_snapshot": getattr(result, "data_snapshot", ""),
        "data_digest": getattr(result, "data_digest", ""),
        "data_quality": getattr(result, "data_quality", {}),
        "config_fingerprint": getattr(result, "config_fingerprint", ""),
        "strategy_fingerprint": getattr(result, "strategy_fingerprint", ""),
        **_data_provenance(),
        "benchmark": benchmark,
        "benchmark_label": _benchmark_label_of(benchmark),
    }


@app.post("/api/backtests", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def submit_backtest_job(req: BacktestRequest, request: Request) -> dict[str, Any]:
    """提交后台回测任务,立即返回 job_id;结果通过 /api/backtests/{id} 查询。"""
    import uuid

    from aquant.runner.progress import PROGRESS_HEADER

    payload = req.model_dump()
    # 后台线程不继承 ContextVar:显式生成 progress_id 并带入任务 payload。
    # 前端带 X-Progress-Id 时用其值(便于提交前后统一跟踪),否则用 job_id。
    pid = request.headers.get(PROGRESS_HEADER) or f"bt_{uuid.uuid4().hex[:10]}"
    payload["_progress_id"] = pid
    job = _get_backtest_jobs(request).submit(payload, _run_backtest_job, job_id=pid)
    return {
        "job_id": job.id,
        "status": job.status,
        "created_at": job.created_at,
        "progress_id": pid,
    }


@app.get("/api/backtests", dependencies=[Depends(require_mcp_token(scope="readonly"))])
def list_backtest_jobs(request: Request, status: str | None = None) -> dict[str, Any]:
    """回测记录:默认全部,可用 status=running/completed/failed/cancelled 过滤。"""
    jobs = _get_backtest_jobs(request).list(status)
    return {"jobs": [j.summary() for j in jobs], "count": len(jobs)}


@app.get("/api/backtests/{jid}", dependencies=[Depends(require_mcp_token(scope="readonly"))])
def get_backtest_job(jid: str, request: Request) -> dict[str, Any]:
    job = _get_backtest_jobs(request).get(jid)
    if job is None:
        raise HTTPException(status_code=404, detail=f"回测任务不存在:{jid}")
    detail = job.detail()
    if job.status == "completed" and job.result is not None and not job.result_persisted:
        detail["result"] = _job_result_payload(job.result, job.request)
    return detail


@app.post("/api/backtests/{jid}/cancel", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def cancel_backtest_job(jid: str, request: Request) -> dict[str, Any]:
    """终止运行中的后台回测;已结束的任务返回 ok=false。"""
    ok = _get_backtest_jobs(request).cancel(jid)
    return {"ok": ok, "id": jid}


class ForwardRequest(BaseModel):
    """信号快照:信号日 + 命中标的;id 即幂等锚点(同 id 同日重复提交不重复记录)。"""

    id: str
    signal_date: str
    codes: list[str]
    bundle_path: str | None = None
    source: str | None = None


def _get_forward_tracker(request: Request):
    if getattr(request.app.state, "forward_tracker", None) is None:
        from aquant.verify.forward import SignalTracker

        request.app.state.forward_tracker = SignalTracker()
    return request.app.state.forward_tracker


def _bundle_for_forward(path: str | None) -> Path:
    from aquant.config.schema import default_bundle_path

    bundle = Path(path) if path else default_bundle_path()
    if not bundle.exists():
        raise HTTPException(
            status_code=400,
            detail=f"回测数据 bundle 不存在:{bundle}。请先构建数据或用 AQUANT_BUNDLE_PATH 指定。",
        )
    return bundle


@app.post("/api/forward", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def create_forward(req: ForwardRequest, request: Request) -> dict[str, Any]:
    """登记信号快照并用本地 bundle 结算已成熟的 D+1/D+5/D+10 前瞻收益。"""
    from aquant.verify.forward import record_and_refresh

    try:
        return record_and_refresh(
            req.id, req.signal_date, req.codes,
            bundle_path=req.bundle_path, source=req.source,
            tracker=_get_forward_tracker(request),
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=f"bundle 不存在:{exc}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/forward", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def list_forward(request: Request) -> dict[str, Any]:
    snapshots = _get_forward_tracker(request).list()
    return {"snapshots": snapshots, "count": len(snapshots)}


@app.post("/api/forward/{sid}/refresh", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def refresh_forward(sid: str, request: Request) -> dict[str, Any]:
    """增量补记已成熟档位;已结算的 horizon 永不改写。"""
    from aquant.verify.forward import load_bars_from_bundle

    store = _get_forward_tracker(request)
    snap = store.get(sid)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"信号快照不存在:{sid}")
    bundle = _bundle_for_forward(None)
    return store.refresh(sid, load_bars_from_bundle(bundle, snap["codes"], snap["signal_date"]))


@app.get("/api/forward/{sid}", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def get_forward(sid: str, request: Request) -> dict[str, Any]:
    snap = _get_forward_tracker(request).get(sid)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"信号快照不存在:{sid}")
    return snap


@app.get("/api/progress/{pid}", dependencies=[Depends(require_mcp_token(scope="readonly"))])
def get_progress(pid: str, since: int = 0) -> dict[str, Any]:
    """回测实时进度与日志(增量):since 为上次拿到的最大 event seq,仅返回更新的事件。

    前端发起任意回测请求时携带 X-Progress-Id: <pid>,即可边跑边查;
    未追踪或已过期的 id 返回 404。
    """
    from aquant.runner.progress import get_registry

    snapshot = get_registry().snapshot(pid, since)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"进度记录不存在或已过期:{pid}")
    return snapshot


def _register_runner_exception_handler() -> None:
    """把 aquant.runner 的 StrategyValidationError 映射为 422 + verdict dict。

    import 语句写在函数体内:runner 依赖(pandas/rqalpha 相关)不可用时降级为
    不注册该映射,API 仍可加载;注册动作本身在模块加载时执行。
    """
    try:
        from aquant.runner.backtest import StrategyValidationError
    except Exception:  # pragma: no cover - runner 依赖不可用时的降级
        return

    @app.exception_handler(StrategyValidationError)
    async def _handle_strategy_validation_error(
        request: Request, exc: StrategyValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": "策略校验未通过,拒绝执行回测。",
                "verdict": exc.verdict.to_dict(),
            },
        )

    from aquant.data.extend import DataUnavailableError, InstrumentUnavailableError
    from aquant.data.quality import DataQualityError

    @app.exception_handler(DataUnavailableError)
    @app.exception_handler(InstrumentUnavailableError)
    async def _handle_data_unavailable(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": "无法获取请求区间/标的的数据,回测已拒绝(未使用数据池旧数据)。",
                "data_error": str(exc),
            },
        )

    @app.exception_handler(DataQualityError)
    async def _handle_data_quality_error(request: Request, exc: DataQualityError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": "数据质检未通过,拒绝执行回测(先修数据,不要修策略)。",
                "data_quality": exc.report.to_dict(),
            },
        )


_register_runner_exception_handler()


# ---------------------------------------------------------------------------
# 多策略竞技场(docs/design.md §1.4:"多 Agent 养蛊式大逃杀"思路的平台化落地):
# 一次提交 1~6 个候选策略,统一过 Layer 1 校验门禁,通过者并行回测,
# 按(年化收益, 夏普)降序排名(复用 verify/metrics 的 rank_candidates/render_ranking)。
# 校验被拒/执行失败的候选只淘汰自己,不中断全场竞技。

class ArenaCandidate(BaseModel):
    """竞技场单个候选:候选名 + 策略源码。"""

    name: str = Field(min_length=1, description="候选名(同场不可重复)")
    code: str = Field(min_length=1, description="RQAlpha 策略源码")


class ArenaRequest(BaseModel):
    """/api/arena 请求体:多候选同场竞技 + 回测区间。"""

    candidates: list[ArenaCandidate] = Field(
        min_length=1, max_length=6, description="策略候选(1~6 个)"
    )
    start: str = Field(description="回测起始日 YYYY-MM-DD")
    end: str = Field(description="回测结束日 YYYY-MM-DD")
    cash: float | None = Field(default=None, description="初始资金,缺省用平台默认")
    benchmark: str | None = Field(
        default=None, description="基准 oid;None=平台默认(上证指数),'none'=不设基准"
    )


@app.post("/api/arena", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def arena(req: ArenaRequest, request: Request) -> dict[str, Any]:
    """多策略竞技场:多 Agent 养蛊式排名(设计来源:docs/design.md §1.4 采纳的
    "多 Agent 养蛊式大逃杀"——多个候选策略同场竞技、按表现动态排名)。

    每个候选先过 Layer 1 校验(含 error → status="rejected",不进入回测);
    通过者经 runner 并行回测(重活在外部子进程,线程只并发发起与收集),
    失败候选 status="failed" 只淘汰自己;成功者按 (年化收益, 夏普) 降序排名。
    bundle 缺失(真实 runner)→ 400 + 构建指引;候选名重复 → 400。
    """
    names = [c.name for c in req.candidates]
    if len(set(names)) != len(names):
        raise HTTPException(status_code=400, detail="候选名重复:同场竞技的候选名必须唯一。")

    runner = _get_runner(request)
    # 真实适配器在执行时从 default_bundle_path() 解析 bundle;缺失属于用户可修复
    # 的环境问题,预检直接给 400 + 指引(而不是等所有候选都 failed 后返回 200)
    if isinstance(runner, RealRunnerAdapter):
        bundle_path = default_bundle_path()
        if not bundle_path.exists():
            return JSONResponse(
                status_code=400,
                content={"detail": BUNDLE_GUIDANCE, "reason": f"数据 bundle 不存在:{bundle_path}"},
            )
    benchmark = _resolve_benchmark(req.benchmark)
    check = _benchmark_check_or_400(benchmark)
    if check is not None:
        return check
    outcome = run_arena(
        [{"name": c.name, "code": c.code} for c in req.candidates],
        req.start,
        req.end,
        cash=req.cash,
        benchmark=benchmark,
        runner=runner,
    )
    outcome["benchmark_label"] = _benchmark_label_of(benchmark)
    return outcome


# ---------------------------------------------------------------------------
# K 线行情(docs/design.md §6"K 线图"路线项的后端数据端点):直接读 bundle
# stocks.h5 的真实价日线(不复权,与回测撮合口径一致,ADR #1),供前端
# lightweight-charts 蜡烛图消费。GET + query 参数,行情查询是只读操作 →
# scope 只需 readonly(token_gate.SCOPE_ROUTES 已登记 /api/kline)。
# 注意:必须注册在前端静态托管(_mount_frontend 的 SPA catch-all)之前,
# 路由按注册顺序匹配,否则 /api/kline 会被 index.html fallback 遮蔽。
from aquant.api.kline import KlineError, load_kline
from fastapi import Query


@app.get("/api/kline", dependencies=[Depends(require_mcp_token(scope="readonly"))])
def kline(
    oid: str = Query(default="", description="合约 order_book_id,如 000001.XSHE"),
    start: str | None = Query(default=None, description="起始日 YYYY-MM-DD(可选)"),
    end: str | None = Query(default=None, description="结束日 YYYY-MM-DD(可选)"),
) -> dict[str, Any]:
    """K 线行情:bundle stocks.h5 真实价日线(最多 500 根,超出等距抽样保留首末)。

    容错与 /api/chat 同型:bundle 缺失 → 400 + BUNDLE_GUIDANCE;oid 不在
    bundle / h5 读取失败 / 日期格式非法 → 400 中文提示(KlineError)。
    """
    oid_val = (oid or "").strip()
    try:
        candles = load_kline(oid_val, start, end)
    except FileNotFoundError as exc:
        return JSONResponse(status_code=400, content={"detail": BUNDLE_GUIDANCE, "reason": str(exc)})
    except KlineError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    return {"oid": oid_val, "start": start, "end": end, "candles": candles}


# ---------------------------------------------------------------------------
# 手动模式:分层验证(docs/design.md Layer 4 的端点化,与 CLI `aquant verify`
# 同管线)——用户自备策略代码、自选样本内/样本外切分与回测参数,平台直接执行
# aquant.verify.pipeline.layered_verification(IS→OOS 两次回测 + 随机基准对照
# + 对比判定 + 模拟盘引导清单)。与 /api/chat 的"生成-校验-回测-复盘"自动编排
# 互补:这里不做任何生成,策略代码原样进管线;激进参数同样由 Layer 1 校验拒绝。
# 注意:必须注册在前端静态托管(_mount_frontend 的 SPA catch-all)之前,
# 路由按注册顺序匹配,否则 /api/verify 会被 index.html fallback 遮蔽。

class VerifyRequest(BaseModel):
    """/api/verify 请求体:用户自备策略代码 + 分层验证区间与可选参数。"""

    code: str = Field(min_length=1, description="RQAlpha 策略源码")
    start: str = Field(description="回测起始日 YYYY-MM-DD")
    end: str = Field(description="回测结束日 YYYY-MM-DD")
    is_ratio: float = Field(
        default=0.7, ge=0.5, le=0.9, description="样本内占比,限 0.5~0.9,越界 422"
    )
    cash: float | None = Field(default=None, description="初始资金,缺省用平台默认")
    benchmark: str | None = Field(
        default=None, description="基准指数 order_book_id(如 000300.XSHG),缺省不做基准对照"
    )
    overrides: dict | None = Field(
        default=None,
        description=(
            "用户自选回测参数覆盖(dict[str, dict]):更保守的值放行,"
            "激进值(如零滑点)被 Layer 1 校验拒绝(422)"
        ),
    )


@app.post("/api/verify", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def verify(req: VerifyRequest) -> dict[str, Any]:
    """分层验证:样本内/样本外两次回测 + 随机基准对照 + 对比判定 + 模拟盘清单。

    与 CLI ``aquant verify`` 同管线(aquant.verify.pipeline.layered_verification)。
    错误语义与既有端点对齐:
    - 策略/参数校验未通过(StrategyValidationError)→ 422 + verdict dict
      (由模块级 runner 异常映射统一处理,与 /api/backtest 同语义);
    - 数据 bundle 缺失(FileNotFoundError)→ 400 + BUNDLE_GUIDANCE 构建指引;
    - 区间不足 40 个交易日等参数问题(ValueError)→ 400 中文提示;
    - 回测执行失败(BacktestExecutionError)→ 500 + 中文 reason(服务端问题)。
    """
    bundle_path = default_bundle_path()
    if not bundle_path.exists():
        # 与 /api/arena 同型的预检:bundle 缺失属于用户可修复的环境问题,
        # 400 + 构建指引,而不是 500
        return JSONResponse(
            status_code=400,
            content={"detail": BUNDLE_GUIDANCE, "reason": f"数据 bundle 不存在:{bundle_path}"},
        )
    # 延迟导入:verify 管线(进而 runner/pandas 相关)依赖不可用时保持 API 可
    # 加载,与 _register_runner_exception_handler 的降级策略一致
    from aquant.runner.backtest import BacktestExecutionError
    from aquant.verify.pipeline import layered_verification

    try:
        lv = layered_verification(
            req.code,
            req.start,
            req.end,
            bundle_path=bundle_path,
            is_ratio=req.is_ratio,
            cash=req.cash,
            benchmark=req.benchmark,
            mod_overrides=req.overrides,
        )
    except FileNotFoundError as exc:
        return JSONResponse(status_code=400, content={"detail": BUNDLE_GUIDANCE, "reason": str(exc)})
    except BacktestExecutionError as exc:
        # 单次回测子进程失败是服务端执行问题:500 + 中文 reason(简单直接)
        return JSONResponse(
            status_code=500,
            content={
                "detail": "分层验证中的回测执行失败,请稍后重试或查看服务端日志。",
                "reason": str(exc),
            },
        )
    except ValueError as exc:
        # 区间 <40 个交易日等参数问题:用户可修复 → 400
        return JSONResponse(status_code=400, content={"detail": f"分层验证参数无法执行:{exc}"})
    comparison = lv.comparison
    return {
        "status": comparison["status"],
        "comparison": comparison,
        "is_metrics": comparison["is_metrics"],
        "oos_metrics": comparison["oos_metrics"],
        "checks": comparison["checks"],
        "report": lv.to_report(),
        "random_baseline_returns": lv.random_baseline_returns,
        "paper_checklist": lv.paper_checklist,
        "is_split": lv.is_split,
        "start": lv.start,
        "end": lv.end,
    }


# ---------------------------------------------------------------------------
# Layer 4 扩展:滚动窗口稳定性(walk-forward)与市场状态分段压力测试。
# 两者都是"一次回测 → 对净值曲线做确定性切片统计"(aquant.verify.robustness),
# 零 LLM;错误语义与 /api/verify 对齐(422 校验 / 400 bundle 或参数 / 500 执行失败)。
# ---------------------------------------------------------------------------
class WalkForwardRequest(BaseModel):
    """/api/verify/walkforward 请求体:策略代码 + 回测区间 + 滚动窗口参数。"""

    code: str = Field(min_length=1, description="RQAlpha 策略源码")
    start: str = Field(description="回测起始日 YYYY-MM-DD")
    end: str = Field(description="回测结束日 YYYY-MM-DD")
    train_days: int = Field(
        default=126, ge=20, le=500,
        description="每个测试窗之前的观察期交易日数(默认约半年)",
    )
    test_days: int = Field(
        default=21, ge=5, le=250,
        description="测试窗长度(交易日,默认约一个月);窗口连续且不重叠",
    )
    cash: float | None = Field(default=None, description="初始资金,缺省用平台默认")
    benchmark: str | None = Field(
        default=None,
        description="超额收益的对照基准 oid;缺省平台默认(上证指数),'none' 亦按默认处理",
    )
    overrides: dict | None = Field(
        default=None,
        description="用户自选回测参数覆盖(dict[str, dict]),越界值由 Layer 1 校验拒绝",
    )


class RegimeRequest(BaseModel):
    """/api/verify/regimes 请求体:策略代码 + 回测区间 + 市场状态划分参数。"""

    code: str = Field(min_length=1, description="RQAlpha 策略源码")
    start: str = Field(description="回测起始日 YYYY-MM-DD")
    end: str = Field(description="回测结束日 YYYY-MM-DD")
    ma_days: int = Field(
        default=60, ge=10, le=250,
        description="划分市场状态所用的基准均线天数(默认 60 日);开头 ma_days-1 天为预热期",
    )
    band: float = Field(
        default=0.02, ge=0.0, le=0.2,
        description="均线偏离阈值:高于 +band 为上行,低于 -band 为下行,其间为震荡",
    )
    cash: float | None = Field(default=None, description="初始资金,缺省用平台默认")
    benchmark: str | None = Field(
        default=None,
        description="用于划分市场状态与对照的基准 oid;缺省平台默认(上证指数),'none' 亦按默认处理",
    )
    overrides: dict | None = Field(
        default=None,
        description="用户自选回测参数覆盖(dict[str, dict]),越界值由 Layer 1 校验拒绝",
    )


def _run_robustness(runner, **kwargs) -> dict[str, Any] | JSONResponse:
    """稳健性分析的公共执行与错误映射(与 /api/verify 同型)。"""
    bundle_path = default_bundle_path()
    if not bundle_path.exists():
        return JSONResponse(
            status_code=400,
            content={"detail": BUNDLE_GUIDANCE, "reason": f"数据 bundle 不存在:{bundle_path}"},
        )
    from aquant.runner.backtest import BacktestExecutionError

    try:
        return runner(**kwargs, bundle_path=bundle_path)
    except FileNotFoundError as exc:
        return JSONResponse(status_code=400, content={"detail": BUNDLE_GUIDANCE, "reason": str(exc)})
    except BacktestExecutionError as exc:
        return JSONResponse(
            status_code=500,
            content={"detail": "稳健性分析中的回测执行失败,请稍后重试或查看服务端日志。", "reason": str(exc)},
        )
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": f"稳健性分析参数无法执行:{exc}"})


@app.post("/api/verify/walkforward", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def verify_walkforward(req: WalkForwardRequest) -> dict[str, Any]:
    """滚动窗口稳定性(walk-forward):连续测试窗的策略 / 基准超额、回撤、波动与判定。

    策略是固定规则的代码,这里不在窗内重新拟合参数 —— 回答的是"同一套规则在不同
    时间段的表现是否稳定"。status=pass 表示各窗口稳定跑赢基准;insufficient 表示
    区间不够长(测试窗少于 3 个)。响应附带人读报告 report。
    """
    from aquant.verify.robustness import format_walk_forward, run_walk_forward

    report = _run_robustness(
        run_walk_forward,
        code=req.code, start=req.start, end=req.end,
        train_days=req.train_days, test_days=req.test_days,
        # 超额收益必须有对照:'none' 与缺省一样按平台默认基准(上证指数)
        cash=req.cash, benchmark=_resolve_benchmark(req.benchmark) or DEFAULT_BENCHMARK_OID,
        mod_overrides=req.overrides,
    )
    if isinstance(report, JSONResponse):
        return report
    report["report"] = format_walk_forward(report)
    return report


@app.post("/api/verify/regimes", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def verify_regimes(req: RegimeRequest) -> dict[str, Any]:
    """市场状态分段压力测试:按基准相对均线的位置把交易日分为上行 / 震荡 / 下行,分段统计。

    status=pass 表示下行市回撤有上限且至少一种状态跑赢基准;insufficient 表示区间覆盖的
    市场状态不足两种。响应附带人读报告 report。
    """
    from aquant.verify.robustness import format_regimes, run_regime_segments

    report = _run_robustness(
        run_regime_segments,
        code=req.code, start=req.start, end=req.end,
        ma_days=req.ma_days, band=req.band,
        # 市场状态必须有基准才能划分:'none' 与缺省一样按平台默认基准(上证指数)
        cash=req.cash, benchmark=_resolve_benchmark(req.benchmark) or DEFAULT_BENCHMARK_OID,
        mod_overrides=req.overrides,
    )
    if isinstance(report, JSONResponse):
        return report
    report["report"] = format_regimes(report)
    return report


# ---------------------------------------------------------------------------
# AI 自动优化闭环(用户需求:"agent 可以根据代码以及回测结果自动调整策略,
# 包括但不限于超参数、策略代码和策略逻辑,从而达到更好的效果"):POST /api/optimize
# 用户传入已就绪策略代码,StrategyOptimizerAgent 按轮次执行"回测 → 诊断 →
# LLM 改码 → 校验(重试)→ 回测(自愈)→ 对比保留",返回 baseline/best/轮次历史。
# 轮内失败(LLM/校验/执行)不抛:记入 rounds[].error 继续下一轮,早停由 agent 控制。
# 注意:必须注册在前端静态托管(_mount_frontend 的 SPA catch-all)之前,
# 路由按注册顺序匹配,否则 /api/optimize 会被 index.html fallback 遮蔽。
from aquant.agents.optimizer import StrategyOptimizerAgent
from aquant.validation.validator import validate_strategy


class OptimizeRequest(BaseModel):
    """/api/optimize 请求体:已就绪策略代码 + 回测区间 + 轮次预算。"""

    code: str = Field(min_length=1, description="待优化的 RQAlpha 策略源码")
    start: str = Field(description="回测起始日 YYYY-MM-DD")
    end: str = Field(description="回测结束日 YYYY-MM-DD")
    rounds: int = Field(
        default=2, ge=1, le=5,
        description="优化轮次预算(1~5,默认 2);连续 2 轮无改进自动早停",
    )
    cash: float | None = Field(default=None, description="初始资金,缺省用平台默认")
    overrides: dict | None = Field(
        default=None,
        description=(
            "用户自选回测参数覆盖(dict[str, dict]):更保守的值放行,"
            "激进值(如零滑点)被 Layer 1 校验拒绝(422)"
        ),
    )


@app.post("/api/optimize", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def optimize(req: OptimizeRequest, request: Request) -> dict[str, Any]:
    """AI 自动优化闭环:回测-诊断-LLM 改码-对比保留,200 返回 OptimizationResult。

    耗时预期:每轮 = 1 次 LLM 生成(约 30~120s)+ 2 次回测(每次数秒);
    rounds 上限 5,整体响应可能需要数分钟,调用方请设置足够长的读超时。
    错误语义与既有端点对齐:
    - 传入代码含 ERROR(validate_strategy 与 editor 同款代码级校验)→ 422 + verdict;
    - 数据 bundle 缺失(FileNotFoundError)→ 400 + BUNDLE_GUIDANCE 构建指引;
    - LLM 服务不可用(LLMAPIError 逃逸时兜底)→ 502 + 中文指引。
    经验库:与 /api/chat 同款 app.state 惰性单例,优化结束 record 最终 best。
    """
    verdict = validate_strategy(req.code)
    if verdict.has_error:
        payload = verdict.to_dict()
        payload["summary"] = ValidationAgent().summarize(verdict)
        return JSONResponse(
            status_code=422,
            content={"detail": "策略校验未通过,拒绝进入优化。", "verdict": payload},
        )
    runner = _get_runner(request)
    if isinstance(runner, RealRunnerAdapter):
        # 真实适配器在执行时从 default_bundle_path() 解析 bundle;缺失属于用户可
        # 修复的环境问题,预检直接给 400 + 指引(与 /api/arena 同型)
        bundle_path = default_bundle_path()
        if not bundle_path.exists():
            return JSONResponse(
                status_code=400,
                content={"detail": BUNDLE_GUIDANCE, "reason": f"数据 bundle 不存在:{bundle_path}"},
            )
    store = getattr(request.app.state, "experience", None)
    if store is None:
        from aquant.agents.experience import ExperienceStore

        store = ExperienceStore()
        request.app.state.experience = store
    tracked = UsageTrackedLLM(_get_llm(request))  # 统计本次请求的 LLM 调用与 token
    agent = StrategyOptimizerAgent(tracked, validate_strategy)
    try:
        result = agent.optimize(
            req.code,
            req.start,
            req.end,
            runner=runner,
            rounds=req.rounds,
            cash=req.cash,
            mod_overrides=req.overrides,
            experience=store,
        )
        result["llm_usage"] = tracked.summary()
        return result
    except FileNotFoundError as exc:
        # bundle 缺失属于用户可修复的环境问题,400 + 指引而非 500
        return JSONResponse(status_code=400, content={"detail": BUNDLE_GUIDANCE, "reason": str(exc)})
    except LLMAPIError as exc:
        # LLM 网络故障(超时/断连/限流)是外部依赖问题,502 + 中文指引而非 500
        return JSONResponse(status_code=502, content={"detail": "LLM 服务暂时不可用,请稍后重试。", "reason": str(exc)})


# ---- 多轮对话会话:策略全程可见/可编辑/可回退/可对比 ------------------------
# 与单轮 /api/chat 并存:会话把每轮对话与每次策略变更都落为版本快照,
# 回退只移动 current 指针,历史永不删除;diff 由后端 difflib 统一计算。
class SessionCreateRequest(BaseModel):
    start: str = Field(description="回测起始日 YYYY-MM-DD")
    end: str = Field(description="回测结束日 YYYY-MM-DD")
    code: str | None = Field(default=None, description="初始策略代码(空则首轮由 Agent 生成)")
    title: str | None = Field(default=None, description="会话标题")
    cash: float | None = Field(default=None, description="初始资金,缺省用平台默认")
    benchmark: str | None = Field(default=None, description="基准 oid 或 'none';None=平台默认(上证指数)")


class SessionUpdateRequest(BaseModel):
    title: str | None = None
    start: str | None = None
    end: str | None = None
    cash: float | None = None
    benchmark: str | None = Field(default=None, description="基准 oid 或 'none';None=不修改")


class SessionTurnRequest(BaseModel):
    text: str = Field(min_length=1, description="本轮对话要求(自然语言)")
    backtest: bool = Field(default=True, description="修改后是否立即回测")


class SessionCodeRequest(BaseModel):
    code: str = Field(min_length=1, description="手动编辑后的完整策略源码")
    message: str | None = Field(default=None, description="本次修改说明")
    backtest: bool = Field(default=False, description="保存后是否立即回测")


class SessionRollbackRequest(BaseModel):
    version_id: str = Field(description="目标历史版本 id(如 v2)")


class SessionTurnUpdateRequest(BaseModel):
    text: str | None = Field(default=None, description="修改后的对话文本")
    role: str | None = Field(default=None, description="角色 user/agent(可选)")
    version_id: str | None = Field(default=None, description="关联版本 id(可选)")
    clear_version_id: bool = Field(default=False, description="True 则解除与版本的关联")


class SessionTurnCreateRequest(BaseModel):
    role: str = Field(description="消息角色:user / agent / note(笔记)")
    text: str = Field(min_length=1, description="消息文本")
    version_id: str | None = Field(default=None, description="可选关联版本 id")


class SessionVersionUpdateRequest(BaseModel):
    message: str | None = Field(default=None, description="修改后的版本说明")
    analysis: str | None = Field(default=None, description="修改后的分析说明")
    source: str | None = Field(default=None, description="版本来源(initial/agent/user/rollback)")


def _get_store(request: Request):
    """会话仓库依赖:app.state.sessions 可注入临时目录(测试),缺省 ~/.aquant/sessions。"""
    if getattr(request.app.state, "sessions", None) is None:
        from aquant.session import SessionStore

        request.app.state.sessions = SessionStore()
    return request.app.state.sessions


def _require_session(request: Request, sid: str) -> dict[str, Any]:
    session = _get_store(request).get(sid)
    if session is None:
        raise HTTPException(status_code=404, detail=f"会话不存在:{sid}")
    return session


def _backtest_version(
    request: Request | None,
    sid: str,
    code: str,
    session: dict[str, Any],
    *,
    store: Any | None = None,
    runner: Any | None = None,
) -> dict[str, Any]:
    """回测指定代码并把指标写回会话当前版本;校验不过抛 422 结构化错误。

    store/runner 显式注入时(direct 模式,无 FastAPI Request)优先使用;
    否则沿用 request.app.state 依赖注入(REST 语义,行为不变)。
    """
    from aquant.agents.orchestrator import (
        _extract_attribution,
        _extract_benchmark_series,
        _extract_daily_holdings,
        _extract_metrics,
        _extract_portfolio_series,
        _extract_run_log,
        _extract_trades,
    )

    start, end = session["start"], session["end"]
    benchmark = _resolve_benchmark(session.get("benchmark"))
    # 基准/标的白名单校验由 adapter 的标自适应接管
    run_config = build_run_config(start, end, cash=session.get("cash"), benchmark=benchmark)
    verifier = ValidationAgent()
    verdict = verifier.validate(code, run_config)
    if verdict.has_error:
        payload = verdict.to_dict()
        payload["summary"] = verifier.summarize(verdict)
        raise HTTPException(status_code=422, detail={"message": "策略校验未通过,拒绝回测", "verdict": payload})
    try:
        exec_kw: dict[str, Any] = {}
        if session.get("cash") is not None:
            exec_kw["cash"] = session["cash"]
        if benchmark:
            exec_kw["benchmark"] = benchmark
        runner_obj = runner if runner is not None else _get_runner(request)
        outcome = BacktestAgent(runner_obj).execute(
            code, start, end, run_config=run_config, **exec_kw
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=f"{BUNDLE_GUIDANCE} 原始错误:{exc}") from exc
    if outcome["rejected"]:
        payload = outcome["verdict"].to_dict()
        payload["summary"] = verifier.summarize(outcome["verdict"])
        raise HTTPException(status_code=422, detail={"message": outcome["reason"], "verdict": payload})
    metrics = _extract_metrics(outcome["result"], start, end)
    series = _extract_portfolio_series(outcome["result"])
    benchmark_series = _extract_benchmark_series(outcome["result"])
    attribution = _extract_attribution(outcome["result"])
    current_id = str(session.get("current_version") or "")
    store_obj = store if store is not None else _get_store(request)
    if current_id:
        store_obj.update_version(
            sid, current_id,
            metrics=metrics, verdict=verdict.to_dict(),
            backtest={
                "portfolio_series": series,
                "benchmark_series": benchmark_series,
                "trades": _extract_trades(outcome["result"]),
                "run_log": _extract_run_log(outcome["result"]),
                "daily_holdings": _extract_daily_holdings(outcome["result"]),
                "metrics": metrics,
                # 精简版归因落盘:下一轮改码 prompt 据此知道"亏损集中在哪里"
                "attribution": _compact_attribution(attribution),
            },
        )
    return {
        "metrics": metrics,
        "portfolio_series": series,
        "benchmark_series": benchmark_series,
        "trades": _extract_trades(outcome["result"]),
        "run_log": _extract_run_log(outcome["result"]),
        "daily_holdings": _extract_daily_holdings(outcome["result"]),
        "attribution": attribution,
        "bundle_extension": outcome["result"].get("bundle_extension")
        if isinstance(outcome["result"], dict) else None,
        "benchmark": benchmark,
        "benchmark_label": _benchmark_label_of(benchmark),
        "verdict": verdict.to_dict(),
    }


@app.get("/api/sessions", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def list_sessions(request: Request) -> dict[str, Any]:
    items = _get_store(request).list()
    return {"sessions": items, "count": len(items)}


@app.post("/api/sessions", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def create_session(req: SessionCreateRequest, request: Request) -> dict[str, Any]:
    session = _get_store(request).create(
        start=req.start, end=req.end, code=req.code, title=req.title, cash=req.cash,
        benchmark=req.benchmark,
    )
    return {"session": session}


@app.get("/api/sessions/{sid}", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def get_session(sid: str, request: Request) -> dict[str, Any]:
    return {"session": _require_session(request, sid)}


@app.patch("/api/sessions/{sid}", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def update_session(sid: str, req: SessionUpdateRequest, request: Request) -> dict[str, Any]:
    _require_session(request, sid)
    session = _get_store(request).update(
        sid, title=req.title, start=req.start, end=req.end, cash=req.cash,
        benchmark=req.benchmark,
    )
    return {"session": session}


@app.delete("/api/sessions/{sid}", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def delete_session(request: Request, sid: str, permanent: bool = False) -> dict[str, Any]:
    """删除会话:默认软删除(移入 .trash/ 可归档);permanent=true 永久抹除不可恢复。"""
    store = _get_store(request)
    removed = store.purge(sid) if permanent else store.delete(sid)
    if not removed:
        raise HTTPException(status_code=404, detail=f"会话不存在:{sid}")
    return {"ok": True, "id": sid, "permanent": permanent}


@app.post("/api/sessions/{sid}/turns", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def session_turn(sid: str, req: SessionTurnRequest, request: Request) -> dict[str, Any]:
    """一轮对话:记录用户消息 → Agent 修改(首轮生成)→ 校验 → 回测 → 落版本与 Agent 消息。

    核心流程在 aquant.session.turns.run_session_turn —— MCP direct 模式的
    platform_session_turn 走同一实现,两种模式行为一致。响应附带 llm_usage
    (本次调用的 LLM 次数与 token 用量,底层客户端不上报时 tokens_reported=False)。
    """
    from aquant.session.turns import EmptyTurnText, run_session_turn

    store = _get_store(request)
    _require_session(request, sid)
    experience = getattr(request.app.state, "experience", None)
    if experience is None:
        from aquant.agents.experience import ExperienceStore

        experience = ExperienceStore()
        request.app.state.experience = experience
    try:
        return run_session_turn(
            store, sid, req.text,
            llm=_get_llm(request),
            make_runner=lambda: _get_runner(request),
            experience=experience,
            resolve_benchmark=_resolve_benchmark,
            benchmark_label_of=_benchmark_label_of,
            backtest=req.backtest,
        )
    except EmptyTurnText as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=f"{BUNDLE_GUIDANCE} 原始错误:{exc}") from exc
    except LLMAPIError as exc:
        raise HTTPException(status_code=502, detail=f"LLM 服务暂时不可用:{exc}") from exc


# ---- 对话消息 CRUD(历史对话可增删改查) -----------------------------------
@app.get("/api/sessions/{sid}/turns", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def list_turns(sid: str, request: Request) -> dict[str, Any]:
    _require_session(request, sid)
    turns = _get_store(request).get_turns(sid)
    return {"turns": turns, "count": len(turns)}


@app.get("/api/sessions/{sid}/turns/{tid}", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def get_turn(sid: str, tid: str, request: Request) -> dict[str, Any]:
    _require_session(request, sid)
    turn = _get_store(request).get_turn(sid, tid)
    if turn is None:
        raise HTTPException(status_code=404, detail=f"对话消息不存在:{tid}")
    return {"turn": turn}


@app.post("/api/sessions/{sid}/turns/message", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def create_turn_message(sid: str, req: SessionTurnCreateRequest, request: Request) -> dict[str, Any]:
    """手工追加一条对话消息(role=user/agent/note),不触发 Agent 与回测。"""
    _require_session(request, sid)
    store = _get_store(request)
    if req.version_id and store.get_version(sid, req.version_id) is None:
        raise HTTPException(status_code=404, detail=f"关联版本不存在:{req.version_id}")
    try:
        turn = store.add_turn(
            sid, role=req.role, text=req.text, version_id=req.version_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"turn": turn, "session": store.get(sid)}


@app.patch("/api/sessions/{sid}/turns/{tid}", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def update_turn(sid: str, tid: str, req: SessionTurnUpdateRequest, request: Request) -> dict[str, Any]:
    _require_session(request, sid)
    store = _get_store(request)
    if req.version_id and store.get_version(sid, req.version_id) is None:
        raise HTTPException(status_code=404, detail=f"关联版本不存在:{req.version_id}")
    try:
        turn = store.update_turn(
            sid, tid, text=req.text, role=req.role,
            version_id=req.version_id, clear_version_id=req.clear_version_id,
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404 if isinstance(exc, KeyError) else 422,
                            detail=str(exc)) from exc
    return {"turn": turn, "session": store.get(sid)}


@app.delete("/api/sessions/{sid}/turns/{tid}", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def delete_turn(sid: str, tid: str, request: Request) -> dict[str, Any]:
    _require_session(request, sid)
    store = _get_store(request)
    try:
        removed = store.delete_turn(sid, tid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "turn": removed, "session": store.get(sid)}


@app.put("/api/sessions/{sid}/code", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def edit_session_code(sid: str, req: SessionCodeRequest, request: Request) -> dict[str, Any]:
    """手动编辑当前策略:校验通过后落为新版本(source=user),可选择立即回测。"""
    from aquant.validation.validator import validate_strategy

    store = _get_store(request)
    session = _require_session(request, sid)
    verdict = validate_strategy(req.code)
    if verdict.has_error:
        payload = verdict.to_dict()
        payload["summary"] = ValidationAgent().summarize(verdict)
        raise HTTPException(
            status_code=422,
            detail={"message": "手动编辑的代码未通过 Layer 1 校验", "verdict": payload},
        )
    version = store.add_version(
        sid, code=req.code, source="user",
        message=req.message or "手动编辑策略代码",
        analysis=req.message or "",
    )
    backtest_result = None
    if req.backtest:
        backtest_result = _backtest_version(request, sid, req.code, store.get(sid))
    store.add_turn(
        sid, role="user", text=f"[手动编辑] {req.message or '更新策略代码'}",
        version_id=version["id"],
    )
    return {"version": version, "backtest": backtest_result, "session": store.get(sid)}


@app.post("/api/sessions/{sid}/backtest", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def backtest_session(sid: str, request: Request) -> dict[str, Any]:
    """回测会话当前版本(原地更新指标,不新增版本),便于编辑后快速验证。"""
    store = _get_store(request)
    session = _require_session(request, sid)
    current = store.current(sid)
    if current is None:
        raise HTTPException(status_code=400, detail="会话尚无策略代码,请先发起对话或手动编辑。")
    result = _backtest_version(request, sid, current["code"], session)
    store.add_turn(
        sid, role="agent",
        text=f"[手动回测] {_session_metrics_summary(result['metrics'])}",
        version_id=current["id"], result=result,
    )
    return {**result, "session": store.get(sid)}


@app.post("/api/sessions/{sid}/rollback", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def rollback_session(sid: str, req: SessionRollbackRequest, request: Request) -> dict[str, Any]:
    """回退到历史版本:不删除任何快照,current 指针可再次前进。"""
    store = _get_store(request)
    _require_session(request, sid)
    try:
        target = store.rollback(sid, req.version_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    store.add_turn(
        sid, role="agent", text=f"[回退] 已切换到版本 {req.version_id}",
        version_id=req.version_id,
    )
    return {"version": target, "session": store.get(sid)}


@app.get("/api/sessions/{sid}/versions", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def list_versions(sid: str, request: Request) -> dict[str, Any]:
    _require_session(request, sid)
    versions = _get_store(request).list_versions(sid)
    return {"versions": versions, "count": len(versions)}


@app.get("/api/sessions/{sid}/versions/{vid}", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def get_version(sid: str, vid: str, request: Request) -> dict[str, Any]:
    _require_session(request, sid)
    version = _get_store(request).get_version(sid, vid)
    if version is None:
        raise HTTPException(status_code=404, detail=f"版本不存在:{vid}")
    return {"version": version}


@app.patch("/api/sessions/{sid}/versions/{vid}", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def update_version(sid: str, vid: str, req: SessionVersionUpdateRequest, request: Request) -> dict[str, Any]:
    """修改版本说明/分析/来源(代码快照不可原地改,改代码请用 PUT /code 新建版本)。"""
    _require_session(request, sid)
    store = _get_store(request)
    try:
        version = store.update_version_meta(
            sid, vid, message=req.message, analysis=req.analysis, source=req.source,
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404 if isinstance(exc, KeyError) else 422,
                            detail=str(exc)) from exc
    return {"version": version, "session": store.get(sid)}


@app.delete("/api/sessions/{sid}/versions/{vid}", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def delete_version(sid: str, vid: str, request: Request) -> dict[str, Any]:
    """永久删除单个策略版本;若为当前版本则 current 回落到父版本。"""
    _require_session(request, sid)
    store = _get_store(request)
    try:
        removed = store.delete_version(sid, vid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "version": removed, "session": store.get(sid)}


@app.get("/api/sessions/{sid}/diff", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def diff_versions(
    request: Request,
    sid: str,
    from_version: str,
    to_version: str | None = None,
) -> dict[str, Any]:
    """两个版本的代码对比;to_version 缺省为当前版本。"""
    from aquant.session import diff_codes

    _require_session(request, sid)
    store = _get_store(request)
    to_version = to_version or str(store.get(sid).get("current_version") or "")
    old = store.get_version(sid, from_version)
    new = store.get_version(sid, to_version)
    if old is None or new is None:
        raise HTTPException(
            status_code=404,
            detail=f"版本不存在:from={from_version}, to={to_version}",
        )
    return diff_codes(
        old["code"], new["code"],
        from_label=f"{from_version} {old.get('message', '')}"[:60],
        to_label=f"{to_version} {new.get('message', '')}"[:60],
    )


# ---- 大模型 API 设置(网页设置页 / 密钥脱敏不回传)-------------------------
# 配置解析的唯一事实来源是 aquant.config.llm_settings(网页设置逐字段优先,其次环境变量
# AQUANT_LLM_*);这里只负责请求体规范化与 HTTP 状态码映射。
class LLMSettingsPayload(BaseModel):
    """保存 / 测试连接的请求体。

    api_key 省略(None)= 沿用已保存的密钥;传空串 = 清除密钥(改用免鉴权端点,
    如本地 Ollama / LM Studio / vLLM)。Base URL 与模型名必填。
    """

    provider: str = "custom"
    base_url: str
    model: str
    api_key: str | None = None
    auth_scheme: str = "bearer"
    timeout: float = DEFAULT_TIMEOUT
    max_retries: int = DEFAULT_MAX_RETRIES
    temperature: float = DEFAULT_TEMPERATURE
    extra_body: dict[str, Any] | None = Field(
        default=None,
        description=(
            "额外请求体(JSON 对象,原样并入 /chat/completions 请求体顶层);"
            '值为 null 表示从默认请求体删除该键,如 {"temperature": null}'
        ),
    )


def _llm_settings_module():
    from aquant.config import llm_settings
    return llm_settings


def _config_from_payload(payload: LLMSettingsPayload) -> LLMConfig:
    """请求体 → LLMConfig(保存与测试连接共用同一套校验规则;非法抛 LLMConfigError)。

    api_key 省略时沿用已保存的密钥;传空串则清除。
    """
    mod = _llm_settings_module()
    if payload.api_key is None:
        api_key = str(mod.load_settings().get("api_key") or "")
    else:
        api_key = payload.api_key
    config = LLMConfig(
        base_url=payload.base_url.strip(),
        model=payload.model.strip(),
        api_key=api_key.strip(),
        auth_scheme=str(payload.auth_scheme or "").strip().lower() or "bearer",
        timeout=payload.timeout,
        max_retries=payload.max_retries,
        temperature=payload.temperature,
        extra_body=payload.extra_body,
    )
    mod.validate_config(config)
    return config


@app.get("/api/settings/llm", dependencies=[Depends(require_mcp_token(scope="readonly"))])
def get_llm_settings() -> dict[str, Any]:
    """已保存的设置(密钥脱敏)+ 当前实际生效的配置来源(网页设置 / 环境变量 / 未配置)。"""
    mod = _llm_settings_module()
    out = mod.redact(mod.load_settings())
    # 仅用环境变量配置时文件里什么都没有:状态区据 effective_* 如实显示"已启用"
    out["effective_source"] = mod.effective_source()
    out["effective_configured"] = mod.llm_configured()
    return out


@app.put("/api/settings/llm", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def save_llm_settings(payload: LLMSettingsPayload, request: Request) -> dict[str, Any]:
    mod = _llm_settings_module()
    try:
        config = _config_from_payload(payload)
    except LLMConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    saved = mod.save_settings({
        "provider": payload.provider,
        "base_url": config.base_url,
        "api_key": config.api_key,
        "model": config.model,
        "auth_scheme": config.auth_scheme,
        "timeout": config.timeout,
        "max_retries": config.max_retries,
        "temperature": config.temperature,
        "extra_body": config.extra_body,
    })
    request.app.state.llm = None  # 下次请求按新配置重建客户端(切换立即生效,无需重启)
    return mod.redact(saved)


@app.delete("/api/settings/llm", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def reset_llm_settings(request: Request) -> dict[str, Any]:
    mod = _llm_settings_module()
    mod.clear_settings()
    request.app.state.llm = None
    return mod.redact({})


@app.post("/api/settings/llm/test", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def test_llm_settings(payload: LLMSettingsPayload) -> dict[str, Any]:
    """用请求体里的配置发一次最小补全验证连通性(密钥省略时沿用已保存的)。

    不重试(max_retries=0):测试连接要的是尽快给出明确的成败与原因。
    """
    import dataclasses

    from aquant.agents.llm import OpenAICompatLLM

    try:
        config = _config_from_payload(payload)
    except LLMConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    client = OpenAICompatLLM.from_config(dataclasses.replace(config, max_retries=0))
    try:
        reply, usage = client.complete_with_usage("You are a connectivity test. Reply with OK.", "ping")
    except LLMAPIError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "detail": str(exc)})
    return {
        "ok": True, "reply": reply[:200], "model": config.model,
        "keyless": config.keyless, "usage": usage,
    }


# ---- 数据源凭据(网页设置页 / 密钥脱敏不回传)---------------------------------
# Tushare Token 与 FRED API Key 的解析唯一事实来源是 aquant.config.data_settings
# (网页设置逐字段优先,其次进程环境变量);sources.make_source() 构造时自动注入,
# 保存后下一次构建/回测立即生效,无需重启。
class DataCredentialsPayload(BaseModel):
    """省略字段(None)= 沿用已保存值;传空串 = 清除该凭据。"""

    tushare_token: str | None = None
    fred_api_key: str | None = None


def _data_settings_module():
    from aquant.config import data_settings
    return data_settings


@app.get("/api/settings/data-credentials",
         dependencies=[Depends(require_mcp_token(scope="readonly"))])
def get_data_credentials() -> dict[str, Any]:
    """已保存的数据源凭据(脱敏)+ 是否由环境变量提供。"""
    mod = _data_settings_module()
    return mod.redact(mod.load_settings())


@app.put("/api/settings/data-credentials",
         dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def save_data_credentials(payload: DataCredentialsPayload) -> dict[str, Any]:
    mod = _data_settings_module()
    saved = mod.load_settings()
    for key in mod.DEFAULTS:
        value = getattr(payload, key, None)
        if value is not None:
            saved[key] = str(value).strip()
    return mod.redact(mod.save_settings(saved))


@app.delete("/api/settings/data-credentials",
            dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def reset_data_credentials() -> dict[str, Any]:
    mod = _data_settings_module()
    mod.clear_settings()
    return mod.redact({})


# ---- 前端静态托管(单容器部署模式,来源:tick-stock-panel 调研结论)-----------
# frontend/dist 由 Vite 构建产出;存在时 FastAPI 直接托管,/api/* 路由优先于
# SPA fallback。dist 不存在时 API 独立运行(纯后端模式)。
def _resolve_static_file(root: Path, full_path: str) -> Path | None:
    """把 URL 路径解析为 root 内的真实文件;越界一律返回 None(调用方回落 SPA 首页)。

    full_path 来自请求、不可信:``..`` 上跳、解码后以 / 开头的绝对路径
    (``Path / "/etc/passwd"`` 会直接丢弃左侧根目录)、指向目录外的符号链接,
    都可能让回退路由把 dist 之外的文件当静态资源返回 —— 而该路由不过 token
    闸门。这里先 resolve 再校验结果仍位于 root 内。
    """
    if not full_path or full_path.startswith("/"):
        return None
    try:
        candidate = (root / full_path).resolve()
        candidate.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    return candidate if candidate.is_file() else None


def _mount_frontend() -> None:
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    dist = Path(__file__).resolve().parents[3] / "frontend" / "dist"
    assets = dist / "assets"
    if not (dist / "index.html").exists():
        return
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")
    dist_root = dist.resolve()

    @app.get("/", include_in_schema=False)
    def _index() -> FileResponse:
        return FileResponse(dist / "index.html")

    # SPA fallback:非 /api 路径全部回落到 index.html(前端路由预留)。
    # 命中真实文件前必须经 _resolve_static_file 校验,越界路径与其它未知路由
    # 同样回落首页(不暴露 dist 之外的文件是否存在)。
    @app.get("/{full_path:path}", include_in_schema=False)
    def _spa(full_path: str) -> FileResponse:
        candidate = _resolve_static_file(dist_root, full_path)
        if candidate is not None:
            return FileResponse(candidate)
        return FileResponse(dist / "index.html")


_mount_frontend()
