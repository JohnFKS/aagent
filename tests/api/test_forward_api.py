"""信号前瞻收益端点:REST + MCP direct 共用同一份本地快照,幂等且受 token 闸门约束。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from aquant.api.main import app
from aquant.api.token_gate import _path_allowed, _reset_rate_limits
from aquant.verify.forward import SignalTracker

SIGNAL_DATE = "2022-01-04"
CODE = "000001.XSHE"


@pytest.fixture()
def client(synthetic_bundle, tmp_path, monkeypatch):
    monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(synthetic_bundle))
    app.state.forward_tracker = SignalTracker(tmp_path / "forward")
    _reset_rate_limits()
    with TestClient(app) as c:
        yield c
    app.state.forward_tracker = None


class TestForwardApi:
    def test_submit_idempotent_get_and_list(self, client):
        body = {"id": "sig1", "signal_date": SIGNAL_DATE, "codes": [CODE], "source": "unit"}
        first = client.post("/api/forward", json=body)
        assert first.status_code == 200, first.text
        snap = first.json()
        assert set(snap["forward"]) == {"d1", "d5", "d10"}
        assert snap["source"] == "unit"

        again = client.post("/api/forward", json=body)
        assert again.json() == snap  # 幂等:同 id 同日不重复登记

        detail = client.get("/api/forward/sig1").json()
        assert detail == snap
        listing = client.get("/api/forward").json()
        assert listing["count"] == 1 and listing["snapshots"][0]["id"] == "sig1"

        changed = client.post("/api/forward", json={**body, "codes": ["600519.XSHG"]})
        assert changed.status_code == 422
        assert client.get("/api/forward/missing").status_code == 404

    def test_refresh_preserves_settled_horizons(self, client):
        client.post("/api/forward", json={
            "id": "sig2", "signal_date": SIGNAL_DATE, "codes": [CODE],
        })
        refreshed = client.post("/api/forward/sig2/refresh")
        assert refreshed.status_code == 200
        assert refreshed.json()["forward"] == client.get("/api/forward/sig2").json()["forward"]
        assert client.post("/api/forward/missing/refresh").status_code == 404

    def test_missing_bundle_returns_400(self, client, tmp_path):
        resp = client.post("/api/forward", json={
            "id": "sig3", "signal_date": SIGNAL_DATE, "codes": [CODE],
            "bundle_path": str(tmp_path / "absent"),
        })
        assert resp.status_code == 400
        assert "bundle" in resp.json()["detail"]

    def test_gate_rules_registered(self):
        assert _path_allowed("readwrite", "/api/forward") is True
        assert _path_allowed("readwrite", "/api/forward/sig1/refresh") is True
        assert _path_allowed("readonly", "/api/forward") is False


class TestMcpDirectForward:
    def test_service_and_tool(self, synthetic_bundle, tmp_path, monkeypatch):
        from aquant.mcp_server import service
        from aquant.mcp_server.server import mcp

        monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(synthetic_bundle))
        monkeypatch.setattr(service, "_FORWARD_TRACKER", SignalTracker(tmp_path / "fwd"))
        status, payload = service.service_request("POST", "/api/forward", {
            "id": "mcp_sig", "signal_date": SIGNAL_DATE, "codes": [CODE],
        })
        assert status == 200 and set(payload["forward"]) == {"d1", "d5", "d10"}
        status2, payload2 = service.service_request("GET", "/api/forward/mcp_sig")
        assert status2 == 200 and payload2 == payload
        names = {t.name for t in mcp._tool_manager.list_tools()}
        assert "platform_forward_returns" in names
