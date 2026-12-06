"""归因在 API 层的贯通:/api/backtest、后台任务结果、会话版本落盘与下一轮改码 prompt。

stub 注入:SessionStore / ExperienceStore 指向 tmp_path,LLM 用 ScriptedLLM(记录 prompt),
runner 用 PortfolioStubRunner(带净值曲线与成交明细);用例结束恢复 app.state。
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from aquant.agents.experience import ExperienceStore
from aquant.api import main as main_mod
from aquant.api.main import app
from aquant.session import SessionStore
from stubs import (
    ATTR_MAX_DRAWDOWN,
    ATTR_PORTFOLIO,
    ATTR_TRADES,
    ATTR_WORST_TRADE_PNL,
    GOOD_CODE,
    PortfolioStubRunner,
    ScriptedLLM,
)

START, END = "2024-01-02", "2024-06-28"
REPLY = f"## 修改说明\n降低仓位。\n\n```python\n{GOOD_CODE}\n```"


@pytest.fixture()
def client(tmp_path):
    app.state.sessions = SessionStore(dir=tmp_path / "sessions")
    app.state.experience = ExperienceStore(dir=tmp_path / "exp")
    app.state.llm = ScriptedLLM([REPLY])
    app.state.runner = PortfolioStubRunner()
    with TestClient(app) as c:
        yield c
    for key in ("sessions", "experience", "llm", "runner"):
        setattr(app.state, key, None)


def _assert_full_attribution(attr: dict) -> None:
    """完整归因(接口响应):数字可由 stub 数据手算复核。"""
    assert attr["trading_days"] == 5
    assert attr["total_return"] == pytest.approx(0.03)
    assert attr["max_drawdown"] == pytest.approx(ATTR_MAX_DRAWDOWN)
    assert attr["drawdowns"][0]["peak_date"] == "2024-01-03"
    assert attr["drawdowns"][0]["trough_date"] == "2024-01-04"
    assert attr["drawdowns"][0]["recovery_date"] == "2024-01-08"
    assert attr["drawdowns"][0]["ongoing"] is False
    assert attr["trades"]["closed_count"] == 6
    assert attr["trades"]["worst"][0]["order_book_id"] == "000001.XSHE"
    assert attr["trades"]["worst"][0]["pnl"] == pytest.approx(ATTR_WORST_TRADE_PNL)
    assert "monthly" in attr and "yearly" in attr


def _assert_compact_attribution(attr: dict) -> None:
    """精简归因(会话版本落盘):保留结论性字段,剔除逐期明细。"""
    assert attr["max_drawdown"] == pytest.approx(ATTR_MAX_DRAWDOWN)
    assert attr["drawdowns"][0]["trough_date"] == "2024-01-04"
    assert attr["trades"]["worst"][0]["pnl"] == pytest.approx(ATTR_WORST_TRADE_PNL)
    assert "monthly" not in attr and "yearly" not in attr


def test_backtest_endpoint_returns_attribution(client):
    resp = client.post("/api/backtest", json={"code": GOOD_CODE, "start": START, "end": END})
    assert resp.status_code == 200, resp.text
    _assert_full_attribution(resp.json()["attribution"])


def test_attribution_is_null_without_portfolio(client):
    """净值序列缺失时 attribution=null(字段恒存在,前端无需判空缺键)。"""

    class _MetricsOnlyRunner:
        def run(self, code, start, end, **kw):
            return {"summary": {"sharpe": 1.1, "max_drawdown": -0.08}, "trades": []}

    app.state.runner = _MetricsOnlyRunner()
    resp = client.post("/api/backtest", json={"code": GOOD_CODE, "start": START, "end": END})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["passed"] is True and body["attribution"] is None
    assert body["metrics"]["sharpe"] == 1.1  # 指标与主链路不受影响


def test_background_job_result_has_attribution(monkeypatch):
    """后台任务:/api/backtests/{id} 的结果里带完整归因。"""

    def runner_with_portfolio(payload, cancel_event):
        return {
            "summary": {"total_returns": 0.03, "sharpe": 1.2},
            "portfolio": [dict(p) for p in ATTR_PORTFOLIO],
            "trades": [dict(t) for t in ATTR_TRADES],
            "run_log": [],
            "daily_holdings": [],
            "verdict": None,
        }

    monkeypatch.setattr(main_mod, "_run_backtest_job", runner_with_portfolio)
    app.state.backtest_jobs = None
    try:
        with TestClient(app) as c:
            resp = c.post("/api/backtests", json={"code": GOOD_CODE, "start": START, "end": END})
            assert resp.status_code == 200, resp.text
            jid = resp.json()["job_id"]
            detail = {}
            for _ in range(100):
                detail = c.get(f"/api/backtests/{jid}").json()
                if detail["status"] == "completed":
                    break
                time.sleep(0.03)
            assert detail["status"] == "completed", detail
            _assert_full_attribution(detail["result"]["attribution"])
    finally:
        app.state.backtest_jobs = None


class TestSessionAttribution:
    def _create(self, client):
        resp = client.post("/api/sessions", json={"start": START, "end": END, "code": GOOD_CODE})
        assert resp.status_code == 200, resp.text
        return resp.json()["session"]["id"]

    def test_session_backtest_persists_compact_attribution(self, client):
        sid = self._create(client)
        resp = client.post(f"/api/sessions/{sid}/backtest")
        assert resp.status_code == 200, resp.text
        _assert_full_attribution(resp.json()["attribution"])

        session = client.get(f"/api/sessions/{sid}").json()["session"]
        assert len(session["versions"]) == 1  # 手动回测不新增版本
        _assert_compact_attribution(session["versions"][0]["backtest"]["attribution"])

    def test_next_turn_prompt_sees_previous_attribution(self, client):
        """会话回测产生归因 → 下一轮改码 prompt 带上"亏损集中在哪里"。"""
        sid = self._create(client)
        assert client.post(f"/api/sessions/{sid}/backtest").status_code == 200

        resp = client.post(f"/api/sessions/{sid}/turns", json={"text": "降低回撤", "backtest": True})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True and data["version_id"] == "v2"

        llm = client.app.state.llm
        assert len(llm.calls) == 1
        user = llm.calls[0][1]
        assert "## 最近一次回测归因" in user
        assert "最大回撤 -11.8%:2024-01-03 → 2024-01-04,2024-01-08 修复" in user
        assert "降低回撤" in user  # 用户要求仍然在,且优先

        # 新版本落盘本轮回测的精简归因;响应体带完整归因
        _assert_full_attribution(data["attribution"])
        version = client.app.state.sessions.get_version(sid, "v2")
        _assert_compact_attribution(version["backtest"]["attribution"])

    def test_turn_without_prior_backtest_has_no_attribution_section(self, client):
        """从未回测过的版本没有归因 → prompt 不出现归因段;本轮回测后仍有新归因。"""
        sid = self._create(client)
        resp = client.post(f"/api/sessions/{sid}/turns", json={"text": "降低回撤", "backtest": True})
        assert resp.status_code == 200, resp.text
        user = client.app.state.llm.calls[0][1]
        assert "最近一次回测归因" not in user and "最近一次回测指标" in user  # 指标段仍在(为空提示)
        _assert_full_attribution(resp.json()["attribution"])

    def test_turn_with_backtest_skipped_has_null_attribution(self, client):
        sid = self._create(client)
        resp = client.post(f"/api/sessions/{sid}/turns", json={"text": "降低回撤", "backtest": False})
        assert resp.status_code == 200, resp.text
        assert resp.json()["attribution"] is None
        version = client.app.state.sessions.get_version(sid, "v2")
        assert version["backtest"]["attribution"] is None
