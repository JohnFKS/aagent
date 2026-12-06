"""Layer 4 扩展端点测试:/api/verify/walkforward 与 /api/verify/regimes。

stub 用例(monkeypatch robustness.run_*):参数透传、错误语义(400 / 422 / 500)、token 闸门;
真实回测用例(会话级合成 bundle):一次回测 → 确定性切片统计的端到端结构。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import aquant.verify.robustness as robustness
from aquant.api import token_gate
from aquant.api.main import BUNDLE_GUIDANCE, app
from aquant.runner.backtest import BacktestExecutionError

START, END = "2024-01-02", "2024-06-28"
BASE = {"code": "def init(context):\n    pass\n", "start": START, "end": END}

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


def _report(kind: str) -> dict:
    return {
        "kind": kind, "status": "pass", "start": START, "end": END, "trading_days": 100,
        "window_count": 3, "tail_days": 1, "train_days": 126, "test_days": 21,
        "windows": [], "summary": {"win_rate": 0.6}, "regimes": {},
        "checks": [{"rule": "window_count", "value": 3, "threshold": ">= 3", "passed": True, "note": "n"}],
        "metrics": {"sharpe": 1.0}, "benchmark": "000001.XSHG",
    }


@pytest.fixture()
def client(monkeypatch, tmp_path):
    (tmp_path / "bundle").mkdir()
    monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(tmp_path / "bundle"))
    with TestClient(app) as c:
        yield c
    token_gate._reset_rate_limits()


def _stub(monkeypatch, name: str, kind: str, **behaviour):
    calls: list[dict] = []

    def fake(code, start, end, bundle_path, **kwargs):
        calls.append({"code": code, "start": start, "end": end, "bundle_path": bundle_path, **kwargs})
        if "exc" in behaviour:
            raise behaviour["exc"]
        return _report(kind)

    monkeypatch.setattr(robustness, name, fake)
    return calls


class TestWalkForwardEndpoint:
    def test_200_forwards_params_and_appends_report(self, client, monkeypatch):
        calls = _stub(monkeypatch, "run_walk_forward", "walk_forward")
        resp = client.post("/api/verify/walkforward", json={
            **BASE, "train_days": 60, "test_days": 10, "cash": 500000, "overrides": {"mod": {"x": 1}},
        })
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["kind"] == "walk_forward" and body["status"] == "pass"
        assert "## 滚动窗口稳定性" in body["report"] and "window_count" in body["report"]
        assert calls == [{
            "code": BASE["code"], "start": START, "end": END,
            "bundle_path": Path(os.environ["AQUANT_BUNDLE_PATH"]),
            "train_days": 60, "test_days": 10, "cash": 500000.0, "benchmark": "000001.XSHG",
            "mod_overrides": {"mod": {"x": 1}},
        }]

    def test_defaults_and_benchmark_none_use_platform_default(self, client, monkeypatch):
        calls = _stub(monkeypatch, "run_walk_forward", "walk_forward")
        resp = client.post("/api/verify/walkforward", json={**BASE, "benchmark": "none"})
        assert resp.status_code == 200
        assert calls[0]["benchmark"] == "000001.XSHG"
        assert calls[0]["train_days"] == 126 and calls[0]["test_days"] == 21

    @pytest.mark.parametrize("override", [{"train_days": 19}, {"train_days": 501}, {"test_days": 4}, {"test_days": 251}])
    def test_out_of_range_params_422(self, client, override):
        resp = client.post("/api/verify/walkforward", json={**BASE, **override})
        assert resp.status_code == 422

    def test_error_semantics(self, client, monkeypatch):
        _stub(monkeypatch, "run_walk_forward", "walk_forward", exc=FileNotFoundError("no data"))
        resp = client.post("/api/verify/walkforward", json=BASE)
        assert resp.status_code == 400 and BUNDLE_GUIDANCE in resp.json()["detail"]
        _stub(monkeypatch, "run_walk_forward", "walk_forward", exc=ValueError("区间太短"))
        resp = client.post("/api/verify/walkforward", json=BASE)
        assert resp.status_code == 400 and "区间太短" in resp.json()["detail"]
        _stub(monkeypatch, "run_walk_forward", "walk_forward", exc=BacktestExecutionError(1, "worker died"))
        resp = client.post("/api/verify/walkforward", json=BASE)
        assert resp.status_code == 500 and "回测执行失败" in resp.json()["detail"]


class TestRegimesEndpoint:
    def test_200_forwards_params_and_appends_report(self, client, monkeypatch):
        calls = _stub(monkeypatch, "run_regime_segments", "regime")
        resp = client.post("/api/verify/regimes", json={
            **BASE, "ma_days": 30, "band": 0.03, "benchmark": "000300.XSHG",
        })
        assert resp.status_code == 200, resp.text
        assert "## 市场状态分段压力测试" in resp.json()["report"]
        assert calls[0]["ma_days"] == 30 and calls[0]["band"] == 0.03
        assert calls[0]["benchmark"] == "000300.XSHG"

    @pytest.mark.parametrize("override", [{"ma_days": 9}, {"ma_days": 251}, {"band": -0.1}, {"band": 0.5}])
    def test_out_of_range_params_422(self, client, override):
        resp = client.post("/api/verify/regimes", json={**BASE, **override})
        assert resp.status_code == 422

    def test_missing_bundle_400(self, client, monkeypatch, tmp_path):
        monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(tmp_path / "missing"))
        resp = client.post("/api/verify/regimes", json=BASE)
        assert resp.status_code == 400 and BUNDLE_GUIDANCE in resp.json()["detail"]


class TestGate:
    def test_readonly_token_forbidden(self, client, monkeypatch):
        monkeypatch.setenv("AQUANT_MCP_TOKENS", '{"tk_ro": {"scope": "readonly"}}')
        headers = {"X-MCP-Token": "tk_ro"}
        assert client.post("/api/verify/walkforward", json=BASE, headers=headers).status_code == 403
        assert client.post("/api/verify/regimes", json=BASE, headers=headers).status_code == 403


class TestRealRun:
    def test_walkforward_on_synthetic_bundle(self, client, synthetic_bundle_env):
        resp = client.post("/api/verify/walkforward", json={
            "code": CHURN_CODE, "start": "2022-01-04", "end": "2024-12-31", "train_days": 21, "test_days": 21,
        })
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["kind"] == "walk_forward" and body["status"] in {"pass", "warning", "fail"}
        assert body["window_count"] == len(body["windows"]) >= 20
        assert body["tail_days"] < 21
        first = body["windows"][0]
        assert set(first) >= {"index", "train_start", "train_end", "test_start", "test_end", "strategy_return",
                              "benchmark_return", "excess", "max_drawdown", "volatility", "closed_trades"}
        assert body["summary"]["worst"]["index"] >= 1
        assert body["metrics"]["sharpe"] is not None
        assert "| # | 测试窗 |" in body["report"]

    def test_regimes_on_synthetic_bundle(self, client, synthetic_bundle_env):
        resp = client.post("/api/verify/regimes", json={
            "code": CHURN_CODE, "start": "2022-01-04", "end": "2024-12-31", "ma_days": 20,
        })
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] in {"pass", "warning", "fail", "insufficient"}
        # 开头的均线预热期不参与统计:基准前 ma_days-1 天无标签;计数从策略第 2 个交易日开始
        assert body["warmup_days"] >= 18
        total = sum(body["regimes"][k]["days"] for k in ("up", "side", "down"))
        assert total == body["classified_days"] > 300
        for key in ("up", "side", "down"):
            seg = body["regimes"][key]
            if seg["days"]:
                assert seg["strategy_return"] is not None and seg["benchmark_return"] is not None
        assert "| 上行 |" in body["report"] and "| 下行 |" in body["report"]
