"""MCP direct 模式测试:进程内直调 aquant 服务(无 REST 服务、无平台 LLM)。

覆盖:
1. service 层分发:health / validate / 未知端点 / token 闸门 / LLM 门禁;
2. direct 模式工具:契约、标的池、校验(含 findings 可读文本)、排名;
3. direct 模式真实回测(合成 bundle,走完整 rqalpha 子进程 + 报告生成);
4. proxy/direct 隔离:conftest 的 proxy 门禁不影响本文件(显式 direct)。
"""

from __future__ import annotations

import asyncio
import json

import pytest

import pandas as pd

from aquant.mcp_server import server, service


BAD_CODE = """
import pandas as pd

def init(context):
    context.s1 = "000001.XSHE"

def handle_bar(context, bar_dict):
    prices = history_bars(context.s1, 20, "1d", "close")
    prices.shift(-1)  # 未来函数
"""

GOOD_CODE = """
from rqalpha.const import POSITION_DIRECTION

def init(context):
    context.s1 = "000001.XSHE"
    context.fast = 5
    context.slow = 20

def handle_bar(context, bar_dict):
    prices = history_bars(context.s1, context.slow + 2, "1d", "close")
    if prices is None or len(prices) < context.slow:
        return
    ma_fast = prices[-context.fast:].mean()
    ma_slow = prices[-context.slow:].mean()
    pos = context.portfolio.get_position(context.s1, POSITION_DIRECTION.LONG)
    if ma_fast > ma_slow and pos.quantity == 0:
        order_target_percent(context.s1, 0.95)
    elif ma_fast < ma_slow and pos.quantity > 0:
        order_target_percent(context.s1, 0.0)
"""

# 高频进出的合规策略(涨买跌卖):保证区间内有已平仓交易,供归因链路断言
CHURN_CODE = """
from rqalpha.const import POSITION_DIRECTION

def init(context):
    context.s1 = "000001.XSHE"

def handle_bar(context, bar_dict):
    prices = history_bars(context.s1, 3, "1d", "close")
    if prices is None or len(prices) < 3:
        return
    pos = context.portfolio.get_position(context.s1, POSITION_DIRECTION.LONG)
    if prices[-1] > prices[-2] and pos.quantity == 0:
        order_target_percent(context.s1, 0.9)
    elif prices[-1] < prices[-2] and pos.quantity > 0:
        order_target_percent(context.s1, 0.0)
"""


@pytest.fixture()
def direct_mode(monkeypatch):
    monkeypatch.setenv("AQUANT_MCP_MODE", "direct")


@pytest.fixture()
def synth_bundle(tmp_path, monkeypatch):
    """合成 bundle(无真实构建哨兵 → 自动扩展不触发)+ AQUANT_BUNDLE_PATH 指向它。"""
    from aquant.data.bundle import build_bundle
    from aquant.data.synthetic_source import SyntheticSource

    src = SyntheticSource(n_instruments=3, start="2023-01-03", end="2023-03-31", seed=5)
    out = build_bundle([src], tmp_path / "bundle")
    monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(out))
    return out


# ---------------------------------------------------------------------------
# service 层分发
# ---------------------------------------------------------------------------

class TestServiceDispatch:
    def test_health(self, direct_mode):
        status, data = service.service_request("GET", "/api/health")
        assert status == 200 and data["status"] == "ok"

    def test_validate_rejects_future_function(self, direct_mode):
        status, data = service.service_request("POST", "/api/validate", {"code": BAD_CODE})
        assert status == 200
        assert data["passed"] is False
        rules = [f["rule"] for f in data["findings"]]
        assert "ast.shift_negative" in rules

    def test_unknown_endpoint_404(self, direct_mode):
        status, data = service.service_request("GET", "/api/nothing")
        assert status == 404

    def test_llm_gated_endpoint_503(self, direct_mode, monkeypatch):
        monkeypatch.delenv("AQUANT_LLM_BASE_URL", raising=False)
        monkeypatch.delenv("AQUANT_LLM_API_KEY", raising=False)
        monkeypatch.delenv("AQUANT_LLM_MODEL", raising=False)
        status, data = service.service_request("POST", "/api/optimize", {"code": GOOD_CODE})
        assert status == 503
        assert "自主闭环" in data["detail"] and "platform_strategy_contract" in data["detail"]

    def test_token_gate_readonly_forbidden(self, direct_mode, monkeypatch):
        monkeypatch.setenv("AQUANT_MCP_TOKEN", "tkn_ro")
        monkeypatch.setenv("AQUANT_MCP_TOKENS", '{"tkn_ro": {"scope": "readonly"}}')
        status, data = service.service_request(
            "POST", "/api/backtest", {"code": GOOD_CODE, "start": "2023-01-03", "end": "2023-02-01"}
        )
        assert status == 403
        monkeypatch.delenv("AQUANT_MCP_TOKEN")
        monkeypatch.delenv("AQUANT_MCP_TOKENS")


# ---------------------------------------------------------------------------
# direct 模式工具
# ---------------------------------------------------------------------------

class TestDirectTools:
    def test_strategy_contract_contains_rules_and_pool(self, direct_mode):
        text = server.platform_strategy_contract()
        assert "init(context)" in text and "handle_bar" in text
        assert "history_bars" in text and "POSITION_DIRECTION" in text
        assert "shift(-n)" in text or "shift(-1)" in text
        assert "标的池" in text  # 附动态标的池段落

    def test_validate_code_direct_returns_findings_text(self, direct_mode):
        text = server.platform_validate_code(BAD_CODE)
        assert "校验未通过" in text and "ast.shift_negative" in text

    def test_rank_strategies_local(self, direct_mode):
        text = server.platform_rank_strategies([
            {"name": "甲", "metrics": {"sharpe": 1.5, "annualized_returns": 0.2, "max_drawdown": 0.1}},
            {"name": "乙", "metrics": {"sharpe": 0.8, "annualized_returns": 0.3, "max_drawdown": 0.4}},
        ])
        assert "最优候选" in text and "甲" in text

    def test_list_instruments_with_synth_bundle(self, direct_mode, synth_bundle):
        text = server.platform_list_instruments()
        assert "数据区间" in text and "2023-01-03" in text

    def test_run_backtest_direct_real_run(self, direct_mode, synth_bundle):
        """direct 模式真实回测:走完整 rqalpha 子进程,输出 JSON + 人读报告。"""
        text = server.platform_run_backtest(GOOD_CODE, "2023-01-10", "2023-02-28")
        json_part, _, report_part = text.partition("\n\n---\n\n")
        parsed = json.loads(json_part)
        assert parsed["passed"] is True
        assert parsed["benchmark"] == "000001.XSHG"  # 默认基准
        assert parsed["benchmark_label"] == "上证指数"
        assert isinstance(parsed["portfolio_series"], list)
        assert "回测报告" in report_part and "核心指标" in report_part

    def test_run_backtest_direct_benchmark_none(self, direct_mode, synth_bundle):
        text = server.platform_run_backtest(GOOD_CODE, "2023-01-10", "2023-02-28", benchmark="none")
        parsed = json.loads(text.partition("\n\n---\n\n")[0])
        assert parsed["benchmark"] is None
        assert parsed["benchmark_series"] == []

    def test_run_backtest_direct_rejected_422(self, direct_mode, synth_bundle):
        text = server.platform_run_backtest(BAD_CODE, "2023-01-10", "2023-02-28")
        assert "回测被校验拦截" in text and "ast.shift_negative" in text

    def test_diagnose_strategy_direct(self, direct_mode, synth_bundle):
        text = server.platform_diagnose_strategy(GOOD_CODE, "2023-01-10", "2023-02-28")
        assert "回测诊断" in text
        assert ("改进线索" in text) or ("未命中任何规则线索" in text)

    def test_diagnose_strategy_includes_attribution_section(self, direct_mode, synth_bundle):
        """诊断输出带确定性归因段:回撤区间表 / 最差交易表 / 月度收益(无 LLM)。"""
        text = server.platform_diagnose_strategy(GOOD_CODE, "2023-01-10", "2023-02-28")
        assert "## 归因诊断(确定性计算,无 LLM)" in text
        assert "### 最差回撤区间" in text and "| 峰值日 | 谷底日 | 深度 |" in text
        assert "### 月度收益(最差 / 最好 3 个月)" in text
        assert "已平仓" in text  # 成交统计行
        assert text.index("回测诊断") < text.index("## 归因诊断")  # 归因段位于指标之后

    def test_run_backtest_direct_returns_attribution(self, direct_mode, synth_bundle):
        """direct 回测输出的 JSON 部分带 attribution(与 REST 响应同构;真实 rqalpha 成交明细口径)。"""
        text = server.platform_run_backtest(CHURN_CODE, "2023-01-10", "2023-03-31")
        parsed = json.loads(text.partition("\n\n---\n\n")[0])
        attr = parsed["attribution"]
        assert attr["trading_days"] >= 50
        assert attr["start"] >= "2023-01-10" and attr["end"] <= "2023-03-31"
        assert attr["max_drawdown"] <= 0
        # rqalpha 成交明细列(datetime/order_book_id/side/last_price/last_quantity/commission/tax)
        # 经 FIFO 配对得到已平仓交易;每笔盈亏与收益率、持有天数齐全
        assert attr["trades"]["closed_count"] >= 3
        assert attr["trades"]["open_lots"] <= 1
        worst = attr["trades"]["worst"][0]
        assert set(worst) == {"order_book_id", "entry_date", "exit_date", "quantity", "entry_price",
                              "exit_price", "pnl", "return_pct", "holding_days"}
        assert worst["entry_date"] < worst["exit_date"] and worst["pnl"] <= 0
        assert attr["benchmark_total_return"] is not None  # 默认基准上证指数
        assert attr["drawdowns"][0]["benchmark_return"] is not None
        # 月度收益带基准对照与超额
        assert {m["period"] for m in attr["monthly"]} == {"2023-01", "2023-02", "2023-03"}
        assert all(m["benchmark_return"] is not None for m in attr["monthly"])

    def test_attribution_trade_pnl_matches_hand_calculation(self, direct_mode, synth_bundle):
        """最差一笔的盈亏可由成交明细手算复核:(卖价-买价)× 数量 - 两端费用。"""
        from aquant.runner.backtest import run_backtest
        from aquant.verify.attribution import closed_trades, compute_from_result

        result = run_backtest(CHURN_CODE, "2023-01-10", "2023-03-31")
        closed, _ = closed_trades(result.trades)
        assert closed, "策略在合成数据上应产生已平仓交易"
        t = min(closed, key=lambda c: c["pnl"])
        row = result.trades
        day = pd.to_datetime(row["datetime"]).dt.strftime("%Y-%m-%d")  # 子进程回传后为 object 列
        same_oid = row["order_book_id"] == t["order_book_id"]
        buy = row[same_oid & (row["side"] == "BUY") & (day == t["entry_date"])].iloc[0]
        sell = row[same_oid & (row["side"] == "SELL") & (day == t["exit_date"])].iloc[0]
        expected = ((sell["last_price"] - buy["last_price"]) * t["quantity"]
                    - buy["commission"] * t["quantity"] / buy["last_quantity"]
                    - (sell["commission"] + sell["tax"]) * t["quantity"] / sell["last_quantity"])
        assert t["pnl"] == pytest.approx(expected, abs=1e-6)
        assert t["return_pct"] == pytest.approx(expected / (buy["last_price"] * t["quantity"]), abs=1e-9)
        assert compute_from_result(result)["trades"]["worst"][0]["pnl"] == round(t["pnl"], 2)

    def test_diagnose_attribution_never_leaks_into_rejection(self, direct_mode, synth_bundle):
        """校验被拦时不回测,自然也没有归因段。"""
        text = server.platform_diagnose_strategy(BAD_CODE, "2023-01-10", "2023-02-28")
        assert "回测被校验拦截" in text
        assert "归因诊断" not in text


# ---------------------------------------------------------------------------
# Layer 4 扩展(direct 模式真实回测):滚动窗口稳定性 / 市场状态分段 / 校验拦截 422
# ---------------------------------------------------------------------------
class TestDirectRobustness:
    WINDOW = {"start": "2023-01-03", "end": "2023-03-31"}  # 合成 bundle 全区间:63 个交易日

    def test_walkforward_real_run(self, direct_mode, synth_bundle):
        status, data = service.service_request(
            "POST", "/api/verify/walkforward",
            {"code": CHURN_CODE, **self.WINDOW, "train_days": 20, "test_days": 5},
        )
        assert status == 200, data
        assert data["kind"] == "walk_forward" and data["status"] in {"pass", "warning", "fail"}
        assert data["window_count"] == len(data["windows"]) == (63 - 20) // 5  # 8 个满长测试窗
        assert data["tail_days"] == 3
        assert data["benchmark"] == "000001.XSHG" and data["metrics"]["sharpe"] is not None
        assert "## 滚动窗口稳定性" in data["report"]
        # 窗口首尾相接、不重叠
        windows = data["windows"]
        assert all(a["test_end"] < b["test_start"] for a, b in zip(windows, windows[1:]))
        assert windows[0]["train_end"] < windows[0]["test_start"]

    def test_walkforward_param_validation(self, direct_mode, synth_bundle):
        bad_values = {"train_days": 5, "test_days": 300, "cash": "many"}
        for field, bad in bad_values.items():
            body = {"code": CHURN_CODE, **self.WINDOW, "train_days": 20, "test_days": 5}
            body[field] = bad
            status, data = service.service_request("POST", "/api/verify/walkforward", body)
            assert status == 422 and data["detail"][0]["loc"] == [field], field
        status, data = service.service_request("POST", "/api/verify/walkforward", {"code": " "})
        assert status == 422

    def test_regimes_real_run(self, direct_mode, synth_bundle):
        status, data = service.service_request(
            "POST", "/api/verify/regimes",
            {"code": CHURN_CODE, **self.WINDOW, "ma_days": 10, "band": 0.02},
        )
        assert status == 200, data
        assert data["kind"] == "regime" and data["status"] in {"pass", "warning", "fail", "insufficient"}
        assert data["ma_days"] == 10 and data["band"] == 0.02
        total = sum(data["regimes"][k]["days"] for k in ("up", "side", "down"))
        assert total == data["classified_days"] > 30
        assert "## 市场状态分段压力测试" in data["report"]
        for field, bad in (("ma_days", 5), ("band", 0.5)):
            body = {"code": CHURN_CODE, **self.WINDOW, "ma_days": 10, "band": 0.02}
            body[field] = bad
            status, payload = service.service_request("POST", "/api/verify/regimes", body)
            assert status == 422 and payload["detail"][0]["loc"] == [field]

    def test_invalid_strategy_is_422_not_500(self, direct_mode, synth_bundle):
        """校验未通过的策略在 direct 模式下应得 422 + verdict(此前冒泡成 500「内部错误」)。"""
        for path, extra in (
            ("/api/verify", {}),
            ("/api/verify/walkforward", {"train_days": 20, "test_days": 5}),
            ("/api/verify/regimes", {"ma_days": 10}),
        ):
            status, data = service.service_request(
                "POST", path, {"code": BAD_CODE, "start": "2023-01-10", "end": "2023-03-31", **extra}
            )
            assert status == 422, (path, data)
            assert "ast.shift_negative" in [f["rule"] for f in data["verdict"]["findings"]]

    def test_missing_bundle_400(self, direct_mode, monkeypatch, tmp_path):
        monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(tmp_path / "missing"))
        status, data = service.service_request(
            "POST", "/api/verify/walkforward", {"code": CHURN_CODE, **self.WINDOW, "train_days": 20, "test_days": 5}
        )
        assert status == 400 and "bundle" in data["detail"]

    def test_tool_wrappers(self, direct_mode, synth_bundle):
        parsed = json.loads(server.platform_verify_walkforward(CHURN_CODE, **self.WINDOW, train_days=20, test_days=5))
        assert parsed["window_count"] == 8 and "## 滚动窗口稳定性" in parsed["report"]
        assert "train_days 必须是 20~500 的整数" in server.platform_verify_walkforward(
            CHURN_CODE, **self.WINDOW, train_days=5
        )
        parsed = json.loads(server.platform_verify_regimes(CHURN_CODE, **self.WINDOW, ma_days=10))
        assert parsed["kind"] == "regime"
        assert "band 必须是 0~0.2" in server.platform_verify_regimes(CHURN_CODE, **self.WINDOW, band=0.9)
        rejected = server.platform_verify_walkforward(BAD_CODE, **self.WINDOW)
        assert "滚动稳定性分析被校验拦截" in rejected and "ast.shift_negative" in rejected


# ---------------------------------------------------------------------------
# direct 模式的平台 LLM:配置解析认网页设置;已启用时在进程内完成与 REST 相同的编排
# (此前 /api/chat、/api/optimize、会话 turn 恒返回 501,且只看环境变量、不认网页设置)
# ---------------------------------------------------------------------------
_LLM_ENV = (
    "AQUANT_LLM_BASE_URL", "AQUANT_LLM_API_KEY", "AQUANT_LLM_MODEL", "AQUANT_LLM_AUTH_SCHEME",
    "AQUANT_LLM_TIMEOUT", "AQUANT_LLM_TEMPERATURE", "AQUANT_LLM_EXTRA_BODY",
)
CODE_ONLY = f"```python\n{GOOD_CODE}\n```"
REVIEW_JSON = '{"findings": []}'


def _clear_llm_env(monkeypatch):
    for name in _LLM_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def platform_llm(monkeypatch, tmp_path):
    """网页设置里保存一套免鉴权配置,并把平台 LLM / 经验库 / 会话仓库换成隔离的假实现。"""
    from aquant.agents.experience import ExperienceStore
    from aquant.config import llm_settings as settings_mod
    from aquant.session import SessionStore
    from stubs import ScriptedLLM

    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("AQUANT_LLM_SETTINGS_PATH", str(tmp_path / "llm_settings.json"))
    settings_mod.save_settings({"base_url": "http://llm.example/v1", "model": "m"})

    class _Factory:
        """每次构造一个新的 ScriptedLLM,回复脚本由各用例设置。"""

        def __init__(self) -> None:
            self.replies: list[str] = []

        def __call__(self):
            assert self.replies, "测试未准备 LLM 回复脚本(或发生了预期之外的 LLM 调用)"
            return ScriptedLLM(self.replies)

    factory = _Factory()
    monkeypatch.setattr(service, "_platform_llm", factory)
    monkeypatch.setattr(service, "_experience", lambda: ExperienceStore(dir=tmp_path / "exp"))
    monkeypatch.setattr(service, "_EXPERIENCE", None)
    monkeypatch.setattr(service, "_STORE", SessionStore(dir=tmp_path / "sessions"))
    return factory


class TestDirectPlatformLlmConfig:
    def test_gate_honours_settings_file_not_only_env(self, direct_mode, monkeypatch, tmp_path):
        from aquant.config import llm_settings as settings_mod

        _clear_llm_env(monkeypatch)
        monkeypatch.setenv("AQUANT_LLM_SETTINGS_PATH", str(tmp_path / "llm_settings.json"))
        assert service._llm_configured() is False
        status, _ = service.service_request(
            "POST", "/api/chat", {"text": "x", "start": "2023-01-10", "end": "2023-02-28"}
        )
        assert status == 503
        # 只在网页设置里保存(免鉴权,没有任何环境变量)→ direct 模式随即认到
        settings_mod.save_settings({"base_url": "http://llm.example/v1", "model": "m"})
        assert service._llm_configured() is True

    def test_unconfigured_503_guides_to_autonomous_loop(self, direct_mode, monkeypatch, tmp_path):
        from aquant.session import SessionStore

        _clear_llm_env(monkeypatch)
        monkeypatch.setenv("AQUANT_LLM_SETTINGS_PATH", str(tmp_path / "llm_settings.json"))
        monkeypatch.setattr(service, "_STORE", SessionStore(dir=tmp_path / "sessions"))
        status, data = service.service_request(
            "POST", "/api/sessions", {"start": "2023-01-10", "end": "2023-03-31", "code": GOOD_CODE}
        )
        sid = data["session"]["id"]
        for path, body in (
            ("/api/chat", {"text": "写个策略", "start": "2023-01-10", "end": "2023-02-28"}),
            ("/api/optimize", {"code": GOOD_CODE, "start": "2023-01-10", "end": "2023-02-28"}),
            (f"/api/sessions/{sid}/turns", {"text": "改一下"}),
        ):
            status, data = service.service_request("POST", path, body)
            assert status == 503 and "自主闭环" in data["detail"], path
            assert "platform_strategy_contract" in data["detail"]
            assert "不支持" not in str(data)  # 不再是"direct 模式不支持完整编排"
        assert service._store().get_turns(sid) == []  # 被门禁挡下:不落用户消息

    def test_broken_config_is_400_with_readable_reason(self, direct_mode, monkeypatch, tmp_path):
        from aquant.config import llm_settings as settings_mod

        _clear_llm_env(monkeypatch)
        monkeypatch.setenv("AQUANT_LLM_SETTINGS_PATH", str(tmp_path / "llm_settings.json"))
        settings_mod.save_settings({"model": "only-model"})  # 缺 Base URL
        status, data = service.service_request("POST", "/api/optimize", {"code": GOOD_CODE, "start": "a", "end": "b"})
        assert status == 400 and "配置不完整" in data["detail"] and "Base URL" in data["detail"]


class TestDirectOrchestration:
    def test_chat_runs_in_process_with_usage_and_attribution(self, direct_mode, synth_bundle, platform_llm):
        platform_llm.replies = [CODE_ONLY, REVIEW_JSON]
        status, data = service.service_request(
            "POST", "/api/chat", {"text": "写一个双均线策略", "start": "2023-01-10", "end": "2023-03-31"},
        )
        assert status == 200, data
        assert data["ok"] is True and "handle_bar" in data["code"]
        assert data["benchmark"] == "000001.XSHG" and data["benchmark_label"] == "上证指数"
        assert data["llm_usage"]["calls"] == 2 and data["llm_usage"]["tokens_reported"] is False
        assert data["attribution"]["trading_days"] > 0  # 与 REST 响应同构:带归因

    def test_chat_validates_params_after_gate(self, direct_mode, synth_bundle, platform_llm):
        status, data = service.service_request(
            "POST", "/api/chat", {"text": "   ", "start": "2023-01-10", "end": "2023-02-28"}
        )
        assert status == 422 and data["detail"][0]["loc"] == ["text"]
        status, data = service.service_request("POST", "/api/chat", {"text": "写个策略"})
        assert status == 422 and data["detail"][0]["loc"] == ["start", "end"]

    def test_optimize_runs_in_process(self, direct_mode, synth_bundle, platform_llm):
        platform_llm.replies = [f"## 优化分析\n微调参数。\n{CODE_ONLY}"]
        status, data = service.service_request(
            "POST", "/api/optimize",
            {"code": GOOD_CODE, "start": "2023-01-10", "end": "2023-03-31", "rounds": 1, "cash": 500000},
        )
        assert status == 200, data
        assert set(data) >= {"baseline", "best", "improved", "rounds", "elapsed_seconds", "error", "llm_usage"}
        assert data["llm_usage"]["calls"] == 1 and len(data["rounds"]) == 1
        assert "attribution" in data["rounds"][0]
        assert data["baseline"]["code"] == GOOD_CODE

    def test_optimize_keeps_rest_error_semantics(self, direct_mode, synth_bundle, platform_llm):
        platform_llm.replies = [CODE_ONLY]
        status, data = service.service_request(
            "POST", "/api/optimize", {"code": BAD_CODE, "start": "2023-01-10", "end": "2023-02-28"}
        )
        assert status == 422 and "校验未通过" in data["detail"]
        assert data["verdict"]["error_count"] >= 1
        assert platform_llm.replies == [CODE_ONLY]  # 校验拦截:不调用 LLM
        status, data = service.service_request(
            "POST", "/api/optimize", {"code": GOOD_CODE, "start": "2023-01-10", "end": "2023-02-28", "rounds": 9}
        )
        assert status == 422 and data["detail"][0]["loc"] == ["rounds"]
        status, data = service.service_request(
            "POST", "/api/optimize", {"code": GOOD_CODE, "start": "2023-01-10", "end": "2023-02-28", "cash": "many"}
        )
        assert status == 422 and data["detail"][0]["loc"] == ["cash"]

    def test_session_turn_runs_in_process(self, direct_mode, synth_bundle, platform_llm):
        status, data = service.service_request(
            "POST", "/api/sessions", {"start": "2023-01-10", "end": "2023-03-31", "code": GOOD_CODE}
        )
        sid = data["session"]["id"]
        platform_llm.replies = [f"## 修改说明\n降低仓位。\n{CODE_ONLY}"]
        status, data = service.service_request(
            "POST", f"/api/sessions/{sid}/turns", {"text": "降低仓位", "backtest": True}
        )
        assert status == 200, data
        assert data["ok"] is True and data["version_id"] == "v2"
        assert data["llm_usage"]["calls"] == 1
        assert data["attribution"]["trading_days"] > 0
        session = data["session"]
        assert [v["id"] for v in session["versions"]] == ["v1", "v2"]
        assert session["versions"][1]["source"] == "agent" and session["versions"][1]["message"] == "降低仓位"
        assert session["versions"][1]["backtest"]["attribution"]["max_drawdown"] <= 0
        assert [t["role"] for t in session["turns"]] == ["user", "agent"]
        # 落盘结果与 REST 走同一实现:重新读取一致
        assert [t["role"] for t in service._store().get_turns(sid)] == ["user", "agent"]

    def test_session_turn_errors(self, direct_mode, synth_bundle, platform_llm):
        platform_llm.replies = [CODE_ONLY]
        status, data = service.service_request("POST", "/api/sessions/s_missing/turns", {"text": "改一下"})
        assert status == 404
        status, data = service.service_request(
            "POST", "/api/sessions", {"start": "2023-01-10", "end": "2023-03-31", "code": GOOD_CODE}
        )
        sid = data["session"]["id"]
        status, data = service.service_request("POST", f"/api/sessions/{sid}/turns", {"text": "   "})
        assert status == 422 and data["detail"][0]["loc"] == ["text"]
        assert service._store().get_turns(sid) == []  # 空文本不落消息
        assert platform_llm.replies == [CODE_ONLY]  # 以上都不该调用 LLM

    def test_unexpected_internal_error_is_500_not_disguised_502(self, direct_mode, synth_bundle, platform_llm, monkeypatch):
        """程序缺陷(TypeError 等)不得被映射成 502「LLM 服务故障」;由 server._request 转 500。"""
        from aquant.mcp_server.server import _request

        def boom(body):
            raise TypeError("bug in orchestration")

        monkeypatch.setattr(service, "_h_chat", boom)
        resp = _request(
            "POST", "/api/chat", json_payload={"text": "x", "start": "2023-01-10", "end": "2023-02-28"}
        )
        assert resp.status_code == 500 and "direct 模式内部错误" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# 工具注册
# ---------------------------------------------------------------------------

def test_new_tools_registered():
    tools = asyncio.run(server.mcp.list_tools())
    names = {t.name for t in tools}
    assert {"platform_strategy_contract", "platform_list_instruments",
            "platform_diagnose_strategy", "platform_rank_strategies"} <= names
