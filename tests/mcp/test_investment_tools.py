"""新增 MCP 投研工具:direct 模式直调 + proxy 模式转发契约。"""
from __future__ import annotations

import json

import httpx
import pytest

pytest.importorskip("mcp", reason="未安装官方 mcp SDK,跳过 MCP 测试")

from aquant.mcp_server import server  # noqa: E402
from aquant.mcp_server import service  # noqa: E402

CONFIG = {"universe": ["000001.XSHE"], "features": {}}


def test_direct_strategy_from_config():
    status, data = service.service_request(
        "POST", "/api/strategy/from-config", {"config": CONFIG}
    )
    assert status == 200 and data["passed"] is True
    assert "def handle_bar" in data["code"]


def test_direct_investment_decide():
    status, data = service.service_request(
        "POST", "/api/investment/decide",
        {"features": {"a": {"momentum": 0.5, "roe": 0.1}}},
    )
    assert status == 200 and data["final"]["role"] == "投资总监"


def test_direct_distill_and_knowledge():
    status, result = service.service_request(
        "POST", "/api/evolution/distill",
        {"trades": [{"日期": "2024-01-02", "代码": "000001.XSHE",
                     "方向": "买入", "数量": 100, "价格": 10}], "notes": "偏好银行"},
    )
    assert status == 200 and result["profile"]["buy_count"] == 1
    status, data = service.service_request(
        "GET", "/api/knowledge/search", query={"q": "不存在的知识条目"}
    )
    assert status == 200 and data["count"] == 0


def test_tool_forwarding_with_mock_transport(monkeypatch):
    monkeypatch.setattr(server, "_mode", lambda: "proxy")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    monkeypatch.setattr(server, "_TRANSPORT", httpx.MockTransport(handler))
    text = server.platform_strategy_from_config(json.dumps(CONFIG))
    assert json.loads(text)["path"] == "/api/strategy/from-config"
    assert seen and seen[0].method == "POST"

    text = server.platform_investment_decide(json.dumps({"a": {"momentum": 0.5}}))
    assert json.loads(text)["path"] == "/api/investment/decide"

    text = server.platform_knowledge_search("银行")
    assert json.loads(text)["path"] == "/api/knowledge/search"


@pytest.mark.parametrize("call", [
    lambda: server.platform_strategy_from_config("not-json"),
    lambda: server.platform_investment_decide("not-json"),
    lambda: server.platform_factor_ic("not-json"),
    lambda: server.platform_distill_expert("not-json"),
])
def test_tool_bad_json_returns_readable_text(call):
    text = call()
    assert "参数错误" in text and "合法 JSON" in text
