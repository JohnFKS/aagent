"""数据纪律端点:质检报告与冻结快照的契约测试(全部离线)。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from aquant.agents.llm import DeterministicLLM
from aquant.api.main import app
from aquant.api.token_gate import _reset_rate_limits


def test_quality_and_snapshot_endpoints(synthetic_bundle_env, monkeypatch):
    monkeypatch.delenv("AQUANT_BUNDLE_SNAPSHOT", raising=False)
    monkeypatch.delenv("AQUANT_MCP_TOKEN", raising=False)
    monkeypatch.delenv("AQUANT_MCP_TOKENS", raising=False)
    _reset_rate_limits()
    app.state.llm = DeterministicLLM()
    with TestClient(app) as client:
        quality = client.get("/api/data/quality").json()
        assert quality["ok"] is True
        assert quality["n_errors"] == 0

        created = client.post("/api/data/snapshots", json={"note": "契约测试"}).json()
        assert created["ok"] is True
        name = created["name"]
        assert created["as_of"]

        listing = client.get("/api/data/snapshots").json()
        assert any(s["name"] == name and s["valid"] for s in listing["snapshots"])

        detail = client.get(f"/api/data/snapshots/{name}").json()
        assert detail["ok"] is True
        assert detail["valid"] is True
        assert detail["manifest"]["note"] == "契约测试"

        # 不存在的快照返回可读错误(路径穿越由 snapshot.load_snapshot 单测覆盖)
        missing = client.get("/api/data/snapshots/no-such-snapshot").json()
        assert missing["ok"] is False
    app.state.llm = None
    _reset_rate_limits()
