"""LLM 设置端点与用量统计的 API 测试(httpx.post 打桩,零网络)。

覆盖:免鉴权端点保存、密钥沿用/清除、非法取值 400、仅环境变量配置时的状态如实显示、
测试连接(不重试、上报用量)、/api/chat 与会话轮次响应里的 llm_usage。
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from aquant.agents.experience import ExperienceStore
from aquant.agents.llm import OpenAICompatLLM
from aquant.api.main import app
from aquant.config import llm_settings as settings_mod
from aquant.session import SessionStore
from stubs import GOOD_CODE, PortfolioStubRunner, ScriptedLLM

START, END = "2024-01-02", "2024-06-28"
BASE = {"provider": "custom", "base_url": "http://llm.example/v1", "model": "test-model"}
KEY = "sk-test-1234567890"
REVIEW_JSON = '{"findings": []}'
REPLY_CODE = f"## 修改说明\n降低仓位。\n\n```python\n{GOOD_CODE}\n```"
CODE_ONLY = f"```python\n{GOOD_CODE}\n```"
_ENV_NAMES = (
    "AQUANT_LLM_BASE_URL", "AQUANT_LLM_API_KEY", "AQUANT_LLM_MODEL", "AQUANT_LLM_AUTH_SCHEME",
    "AQUANT_LLM_TIMEOUT", "AQUANT_LLM_TEMPERATURE", "AQUANT_LLM_EXTRA_BODY",
)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AQUANT_LLM_SETTINGS_PATH", str(tmp_path / "llm_settings.json"))
    app.state.llm = None
    app.state.runner = None
    app.state.experience = ExperienceStore(dir=tmp_path / "exp")
    with TestClient(app) as c:
        yield c
    app.state.llm = None
    app.state.runner = None
    app.state.experience = None


def _ok_payload(content: str, tokens: int = 18) -> dict:
    return {"choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": tokens - 4, "completion_tokens": 4, "total_tokens": tokens}}


def _patch_post(monkeypatch, replies, status: int = 200):
    """按脚本依次返回响应;记录每次请求的 headers。"""
    captured: list[dict] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.append({"url": url, "json": json, "headers": headers})
        content = replies.pop(0)
        return httpx.Response(status, request=httpx.Request("POST", url), json=_ok_payload(content))

    monkeypatch.setattr(httpx, "post", fake_post)
    return captured


class TestSaveAndGet:
    def test_keyless_save_and_get(self, client):
        resp = client.put("/api/settings/llm", json={
            **BASE, "temperature": 0.7, "extra_body": {"temperature": None, "top_k": 5},
        })
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["configured"] is True and body["has_api_key"] is False and body["keyless"] is True
        assert "api_key" not in body
        got = client.get("/api/settings/llm").json()
        assert got["model"] == "test-model" and got["temperature"] == 0.7
        assert got["extra_body"] == {"temperature": None, "top_k": 5}
        assert got["effective_source"] == "settings_file" and got["effective_configured"] is True
        # 保存后统一解析入口直接可用(MCP direct 与 REST 共用):免鉴权
        config = settings_mod.resolve_llm_config()
        assert config.keyless and config.temperature == 0.7

    def test_key_kept_when_omitted_and_cleared_by_empty_string(self, client):
        assert client.put("/api/settings/llm", json={**BASE, "api_key": KEY}).json()["has_api_key"] is True
        # 再次保存不带 api_key(前端不回传已保存的密钥)→ 沿用
        body = client.put("/api/settings/llm", json=BASE).json()
        assert body["has_api_key"] is True and body["api_key_hint"] == "sk-t••••7890"
        assert "api_key" not in body  # 明文永不回传
        # 显式传空串 → 清除密钥(切换到免鉴权端点)
        body = client.put("/api/settings/llm", json={**BASE, "api_key": ""}).json()
        assert body["has_api_key"] is False and body["keyless"] is True

    def test_saved_settings_take_effect_on_next_request(self, client, monkeypatch):
        """保存即生效:app.state.llm 被置空,下一次请求按新配置重建客户端。"""
        client.put("/api/settings/llm", json={**BASE, "api_key": KEY})
        assert app.state.llm is None
        app.state.runner = PortfolioStubRunner()
        captured = _patch_post(monkeypatch, [CODE_ONLY, REVIEW_JSON])
        resp = client.post("/api/chat", json={"text": "写一个双均线策略", "start": START, "end": END})
        assert resp.status_code == 200, resp.text
        # 新客户端确实按刚保存的配置构造:请求打到保存的 Base URL 并带上保存的密钥
        assert all(c["url"] == "http://llm.example/v1/chat/completions" for c in captured)
        assert all(c["headers"] == {"Authorization": f"Bearer {KEY}"} for c in captured)
        assert resp.json()["llm_usage"]["calls"] == 2

    @pytest.mark.parametrize(
        "override, message",
        [
            ({"base_url": "  "}, "Base URL"),
            ({"model": ""}, "模型名"),
            ({"auth_scheme": "basic"}, "认证方式"),
            ({"timeout": 0}, "超时"),
            ({"timeout": 99999}, "超时"),
            ({"max_retries": 9}, "重试次数"),
            ({"temperature": 3}, "温度"),
        ],
    )
    def test_invalid_settings_rejected_400_and_not_persisted(self, client, override, message):
        resp = client.put("/api/settings/llm", json={**BASE, **override})
        assert resp.status_code == 400, resp.text
        assert message in resp.json()["detail"]
        assert client.get("/api/settings/llm").json()["configured"] is False

    def test_extra_body_must_be_object(self, client):
        resp = client.put("/api/settings/llm", json={**BASE, "extra_body": [1, 2]})
        assert resp.status_code == 422

    def test_env_only_config_is_reported_as_effective(self, client, monkeypatch):
        monkeypatch.setenv(settings_mod.ENV_BASE_URL, "http://llm.example/v1")
        monkeypatch.setenv(settings_mod.ENV_MODEL, "env-model")
        got = client.get("/api/settings/llm").json()
        assert got["configured"] is False  # 文件里没有保存任何设置
        assert got["effective_configured"] is True and got["effective_source"] == "env"

    def test_reset_clears_everything(self, client):
        client.put("/api/settings/llm", json={**BASE, "api_key": KEY})
        body = client.delete("/api/settings/llm").json()
        assert body["configured"] is False and body["has_api_key"] is False
        assert settings_mod.resolve_llm_config() is None


class TestConnectionTest:
    def test_ok_reports_usage_and_keyless(self, client, monkeypatch):
        captured = _patch_post(monkeypatch, ["OK"])
        resp = client.post("/api/settings/llm/test", json=BASE)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True and body["reply"] == "OK"
        assert body["keyless"] is True and body["model"] == "test-model"
        assert body["usage"] == {"prompt_tokens": 14, "completion_tokens": 4, "total_tokens": 18}
        assert captured[0]["headers"] == {}  # 免鉴权:不带认证头

    def test_uses_saved_key_when_omitted(self, client, monkeypatch):
        client.put("/api/settings/llm", json={**BASE, "api_key": KEY})
        captured = _patch_post(monkeypatch, ["OK"])
        body = client.post("/api/settings/llm/test", json=BASE).json()
        assert body["ok"] is True and body["keyless"] is False
        assert captured[0]["headers"] == {"Authorization": f"Bearer {KEY}"}

    def test_failure_is_400_without_retry(self, client, monkeypatch):
        calls: list[int] = []

        def fake_post(url, json=None, headers=None, timeout=None):
            calls.append(1)
            return httpx.Response(503, request=httpx.Request("POST", url), json={"error": "down"})

        monkeypatch.setattr(httpx, "post", fake_post)
        resp = client.post("/api/settings/llm/test", json={**BASE, "api_key": "bad", "max_retries": 5})
        assert resp.status_code == 400
        assert resp.json()["ok"] is False and "503" in resp.json()["detail"]
        assert len(calls) == 1  # 测试连接要尽快给出明确结果:即使配置了重试次数也不重试

    def test_invalid_payload_400_without_network(self, client, monkeypatch):
        def never(*args, **kwargs):  # pragma: no cover - 不应被调用
            raise AssertionError("非法配置不应发起网络请求")

        monkeypatch.setattr(httpx, "post", never)
        resp = client.post("/api/settings/llm/test", json={**BASE, "auth_scheme": "basic"})
        assert resp.status_code == 400 and "认证方式" in resp.json()["detail"]


class TestLlmUsageInResponses:
    def test_chat_reports_calls_and_tokens(self, client, monkeypatch):
        """真实 OpenAICompatLLM + 打桩 HTTP:两次调用(生成 + 评审)的 token 被累计到响应。"""
        app.state.llm = OpenAICompatLLM("http://x", "k", "m", max_retries=0)
        app.state.runner = PortfolioStubRunner()
        _patch_post(monkeypatch, [CODE_ONLY, REVIEW_JSON])
        resp = client.post("/api/chat", json={"text": "写一个双均线策略", "start": START, "end": END})
        assert resp.status_code == 200, resp.text
        usage = resp.json()["llm_usage"]
        assert usage == {"calls": 2, "prompt_tokens": 28, "completion_tokens": 8,
                         "total_tokens": 36, "tokens_reported": True}

    def test_usage_counts_calls_even_for_clients_without_token_stats(self, client):
        app.state.llm = ScriptedLLM([CODE_ONLY, REVIEW_JSON])
        app.state.runner = PortfolioStubRunner()
        resp = client.post("/api/chat", json={"text": "写一个双均线策略", "start": START, "end": END})
        assert resp.status_code == 200, resp.text
        assert resp.json()["llm_usage"] == {
            "calls": 2, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "tokens_reported": False,
        }

    def test_session_turn_reports_usage_and_persists_attribution(self, client, monkeypatch):
        app.state.sessions = SessionStore(dir=client.app.state.experience.dir.parent / "sessions")
        try:
            sid = client.post("/api/sessions", json={"start": START, "end": END, "code": GOOD_CODE}).json()["session"]["id"]
            app.state.llm = OpenAICompatLLM("http://x", "k", "m", max_retries=0)
            app.state.runner = PortfolioStubRunner()
            _patch_post(monkeypatch, [REPLY_CODE])
            resp = client.post(f"/api/sessions/{sid}/turns", json={"text": "降低回撤", "backtest": True})
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["ok"] is True and data["version_id"] == "v2"
            assert data["llm_usage"]["calls"] == 1 and data["llm_usage"]["total_tokens"] == 18
            # 该轮的 Agent 消息落盘精简归因(重新打开会话时前端据此展示)
            agent_turn = [t for t in client.get(f"/api/sessions/{sid}/turns").json()["turns"] if t["role"] == "agent"][-1]
            assert agent_turn["result"]["attribution"]["max_drawdown"] == pytest.approx(-0.117647, abs=1e-6)
        finally:
            app.state.sessions = None

    def test_empty_turn_text_is_422(self, client):
        app.state.sessions = SessionStore(dir=client.app.state.experience.dir.parent / "sessions")
        try:
            sid = client.post("/api/sessions", json={"start": START, "end": END, "code": GOOD_CODE}).json()["session"]["id"]
            app.state.llm = ScriptedLLM([])
            resp = client.post(f"/api/sessions/{sid}/turns", json={"text": "   "})
            assert resp.status_code == 422
            assert client.get(f"/api/sessions/{sid}").json()["session"]["turns"] == []  # 空文本不落消息
        finally:
            app.state.sessions = None
