"""OpenAI 兼容客户端与用量统计测试(monkeypatch httpx.post 与退避等待,零网络、零等待)。

覆盖:免鉴权端点、认证头、额外请求体(并入 / null 删除)、429 与 5xx 退避重试
(Retry-After)、不重试的 4xx、token 用量累计、UsageTrackedLLM、make_llm 的配置装配。
"""

from __future__ import annotations

import httpx
import pytest

import aquant.agents.llm as llm_mod
from aquant.agents.llm import (
    DeterministicLLM,
    LLMAPIError,
    LLMClient,
    OpenAICompatLLM,
    UsageTrackedLLM,
    make_llm,
)
from aquant.config import llm_settings as settings_mod

OK = {"choices": [{"message": {"content": "策略代码"}}], "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """去掉重试退避的真实等待,并记录每次等待时长。"""
    sleeps: list[float] = []
    monkeypatch.setattr(llm_mod, "_sleep", sleeps.append)
    return sleeps


class _Transport:
    """按脚本依次返回响应 / 抛异常,并记录每次请求的 url / json / headers。"""

    def __init__(self, monkeypatch, script):
        self.script = list(script)
        self.requests: list[dict] = []

        def fake_post(url, json=None, headers=None, timeout=None):
            self.requests.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            status, payload, extra_headers = step
            return httpx.Response(
                status, request=httpx.Request("POST", url), json=payload, headers=extra_headers,
            )

        monkeypatch.setattr(httpx, "post", fake_post)


def _resp(status=200, payload=None, **headers):
    return (status, payload if payload is not None else OK, headers)


class TestRequestShape:
    def test_bearer_auth_and_payload(self, monkeypatch):
        t = _Transport(monkeypatch, [_resp()])
        llm = OpenAICompatLLM("http://llm.example/v1/", "secret", "glm-4")
        assert llm.complete("system", "user") == "策略代码"
        sent = t.requests[0]
        assert sent["url"] == "http://llm.example/v1/chat/completions"
        assert sent["headers"] == {"Authorization": "Bearer secret"}
        assert sent["json"]["model"] == "glm-4"
        assert sent["json"]["messages"] == [
            {"role": "system", "content": "system"}, {"role": "user", "content": "user"},
        ]
        assert sent["json"]["temperature"] == 0.2
        assert sent["timeout"] == 120.0

    def test_api_key_scheme(self, monkeypatch):
        t = _Transport(monkeypatch, [_resp()])
        OpenAICompatLLM("http://llm.example", "k", "m", auth_scheme="api-key").complete("s", "u")
        assert t.requests[0]["headers"] == {"api-key": "k"}

    def test_keyless_sends_no_auth_header(self, monkeypatch):
        t = _Transport(monkeypatch, [_resp()])
        llm = OpenAICompatLLM("http://127.0.0.1:11434/v1", "", "qwen2.5:7b", auth_scheme="api-key")
        assert llm.complete("s", "u") == "策略代码"
        assert t.requests[0]["headers"] == {}

    def test_extra_body_merges_and_null_deletes(self, monkeypatch):
        """extra_body 原样并入请求体顶层;值为 null 的键从默认请求体删除。"""
        t = _Transport(monkeypatch, [_resp()])
        llm = OpenAICompatLLM(
            "http://llm.example", "k", "m", temperature=0.9,
            extra_body={"temperature": None, "thinking": {"type": "disabled"}, "top_k": 5},
        )
        llm.complete("s", "u")
        body = t.requests[0]["json"]
        assert "temperature" not in body  # 适配不接受该参数的推理模型
        assert body["thinking"] == {"type": "disabled"} and body["top_k"] == 5
        assert body["model"] == "m"

    def test_configurable_temperature_and_timeout(self, monkeypatch):
        t = _Transport(monkeypatch, [_resp()])
        OpenAICompatLLM("http://x", "k", "m", timeout=300, temperature=0.5).complete("s", "u")
        assert t.requests[0]["json"]["temperature"] == 0.5
        assert t.requests[0]["timeout"] == 300

    def test_from_config(self):
        cfg = settings_mod.LLMConfig(
            base_url="http://x/v1/", model="m", api_key="k", auth_scheme="api-key", timeout=90,
            max_retries=4, temperature=0.3, extra_body={"top_p": 0.9},
        )
        llm = OpenAICompatLLM.from_config(cfg)
        assert (llm.base_url, llm.model, llm.api_key, llm.auth_scheme) == ("http://x/v1", "m", "k", "api-key")
        assert (llm.timeout, llm.max_retries, llm.temperature, llm.extra_body) == (90, 4, 0.3, {"top_p": 0.9})

    @pytest.mark.parametrize(
        "kwargs, message",
        [
            ({"base_url": "", "model": "m"}, "base_url"),
            ({"base_url": "http://x", "model": "  "}, "model"),
            ({"base_url": "http://x", "model": "m", "auth_scheme": "basic"}, "auth_scheme"),
        ],
    )
    def test_constructor_validation(self, kwargs, message):
        with pytest.raises(ValueError, match=message):
            OpenAICompatLLM(**kwargs)


class TestRetry:
    def test_429_then_success_retries(self, monkeypatch, no_sleep):
        t = _Transport(monkeypatch, [_resp(429, {"error": "rate"}, **{"Retry-After": "7"}), _resp()])
        llm = OpenAICompatLLM("http://llm.example", "k", "m")
        assert llm.complete("s", "u") == "策略代码"
        assert len(t.requests) == 2
        assert no_sleep == [7.0]  # 尊重 Retry-After

    def test_5xx_exponential_backoff_then_gives_up(self, monkeypatch, no_sleep):
        t = _Transport(monkeypatch, [_resp(503, {"error": "down"})] * 3)
        llm = OpenAICompatLLM("http://llm.example", "k", "m", max_retries=2)
        with pytest.raises(LLMAPIError) as excinfo:
            llm.complete("s", "u")
        assert "503" in str(excinfo.value)
        assert len(t.requests) == 3  # 1 次 + 2 次重试
        assert no_sleep == [2.0, 4.0]

    def test_retry_after_capped_and_backoff_capped(self, monkeypatch, no_sleep):
        t = _Transport(monkeypatch, [_resp(429, {}, **{"Retry-After": "600"}), _resp()])
        OpenAICompatLLM("http://x", "k", "m").complete("s", "u")
        assert no_sleep == [llm_mod.MAX_BACKOFF_SECONDS]
        assert llm_mod.MAX_BACKOFF_SECONDS == 30.0

    def test_retry_after_http_date(self, monkeypatch, no_sleep):
        t = _Transport(monkeypatch, [_resp(429, {}, **{"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}), _resp()])
        OpenAICompatLLM("http://x", "k", "m").complete("s", "u")
        assert no_sleep == [0.0]  # 过去的日期 → 不等待

    def test_network_error_retried_then_wrapped(self, monkeypatch, no_sleep):
        _Transport(monkeypatch, [httpx.ConnectError("connection refused")] * 2 + [_resp()])
        llm = OpenAICompatLLM("http://x", "k", "m", max_retries=2)
        assert llm.complete("s", "u") == "策略代码"
        assert no_sleep == [2.0, 4.0]

        _Transport(monkeypatch, [httpx.ConnectError("connection refused")])
        with pytest.raises(LLMAPIError, match="connection refused"):
            OpenAICompatLLM("http://x", "k", "m", max_retries=0).complete("s", "u")

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
    def test_non_retryable_4xx_fails_fast(self, monkeypatch, no_sleep, status):
        t = _Transport(monkeypatch, [_resp(status, {"error": "bad request"})])
        with pytest.raises(LLMAPIError, match=str(status)):
            OpenAICompatLLM("http://x", "k", "m").complete("s", "u")
        assert len(t.requests) == 1 and no_sleep == []

    def test_max_retries_zero_disables_retry(self, monkeypatch, no_sleep):
        t = _Transport(monkeypatch, [_resp(503, {})])
        with pytest.raises(LLMAPIError):
            OpenAICompatLLM("http://x", "k", "m", max_retries=0).complete("s", "u")
        assert len(t.requests) == 1 and no_sleep == []

    def test_bad_payload_raises(self, monkeypatch):
        _Transport(monkeypatch, [_resp(200, {"unexpected": True})])
        with pytest.raises(LLMAPIError, match="不符合 OpenAI 兼容协议"):
            OpenAICompatLLM("http://x", "k", "m").complete("s", "u")


class TestUsage:
    def test_usage_accumulates_and_counts_requests(self, monkeypatch):
        t = _Transport(monkeypatch, [_resp(429, {}), _resp(), _resp(200, {"choices": [{"message": {"content": "x"}}],
                                                                        "usage": {"input_tokens": 5, "output_tokens": 2}})])
        llm = OpenAICompatLLM("http://x", "k", "m")
        text, usage = llm.complete_with_usage("s", "u")
        assert text == "策略代码" and usage == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
        llm.complete("s", "u")  # 新旧列名(input/output_tokens)同样识别,total 缺失时相加
        assert llm.usage == {"calls": 2, "requests": 3, "prompt_tokens": 16, "completion_tokens": 9, "total_tokens": 25}

    def test_missing_usage_returns_none(self, monkeypatch):
        _Transport(monkeypatch, [_resp(200, {"choices": [{"message": {"content": "x"}}]})])
        llm = OpenAICompatLLM("http://x", "k", "m")
        assert llm.complete_with_usage("s", "u") == ("x", None)
        assert llm.usage["total_tokens"] == 0 and llm.usage["calls"] == 1

    def test_failed_call_still_counted(self, monkeypatch):
        _Transport(monkeypatch, [_resp(401, {})])
        llm = OpenAICompatLLM("http://x", "k", "m", max_retries=0)
        with pytest.raises(LLMAPIError):
            llm.complete("s", "u")
        assert llm.usage["calls"] == 1 and llm.usage["requests"] == 1


class _UsageLLM:
    """带 complete_with_usage 的假客户端(模拟 OpenAICompatLLM)。"""

    def __init__(self, fail_first: bool = False) -> None:
        self.calls = 0
        self.fail_first = fail_first

    def complete_with_usage(self, system, user):
        self.calls += 1
        if self.fail_first and self.calls == 1:
            raise LLMAPIError("boom")
        return f"ok{self.calls}", {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}

    def complete(self, system, user):
        return self.complete_with_usage(system, user)[0]


class TestUsageTrackedLLM:
    def test_satisfies_llm_client_protocol(self):
        assert isinstance(UsageTrackedLLM(DeterministicLLM()), LLMClient)

    def test_tokens_accumulate_and_failures_counted(self):
        tracked = UsageTrackedLLM(_UsageLLM(fail_first=True))
        with pytest.raises(LLMAPIError):
            tracked.complete("s", "u")
        assert tracked.complete("s", "u") == "ok2"
        assert tracked.summary() == {
            "calls": 2, "prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "tokens_reported": True,
        }

    def test_client_without_usage_reports_calls_only(self):
        tracked = UsageTrackedLLM(DeterministicLLM())
        assert "def init(context):" in tracked.complete("系统", "写一个双均线策略")
        assert tracked.complete("评审 JSON", "u").startswith("{")
        assert tracked.summary() == {
            "calls": 2, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "tokens_reported": False,
        }

    def test_backed_by_real_client(self, monkeypatch):
        _Transport(monkeypatch, [_resp()])
        tracked = UsageTrackedLLM(OpenAICompatLLM("http://x", "k", "m"))
        assert tracked.complete("s", "u") == "策略代码"
        assert tracked.summary()["total_tokens"] == 18


class TestMakeLLM:
    def _clear(self, monkeypatch, tmp_path):
        for name in (
            settings_mod.ENV_BASE_URL, settings_mod.ENV_API_KEY, settings_mod.ENV_MODEL,
            settings_mod.ENV_AUTH_SCHEME, settings_mod.ENV_TIMEOUT, settings_mod.ENV_TEMPERATURE,
            settings_mod.ENV_EXTRA_BODY,
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("AQUANT_LLM_SETTINGS_PATH", str(tmp_path / "llm_settings.json"))

    def test_env_builds_client_from_config(self, monkeypatch, tmp_path):
        self._clear(monkeypatch, tmp_path)
        monkeypatch.setenv(settings_mod.ENV_BASE_URL, "http://llm.example/v1")
        monkeypatch.setenv(settings_mod.ENV_API_KEY, "k")
        monkeypatch.setenv(settings_mod.ENV_MODEL, "m")
        monkeypatch.setenv(settings_mod.ENV_TIMEOUT, "240")
        monkeypatch.setenv(settings_mod.ENV_EXTRA_BODY, '{"top_p": 0.8}')
        llm = make_llm()
        assert isinstance(llm, OpenAICompatLLM)
        assert (llm.base_url, llm.api_key, llm.model, llm.timeout, llm.extra_body) == (
            "http://llm.example/v1", "k", "m", 240.0, {"top_p": 0.8},
        )

    def test_keyless_env(self, monkeypatch, tmp_path):
        self._clear(monkeypatch, tmp_path)
        monkeypatch.setenv(settings_mod.ENV_BASE_URL, "http://127.0.0.1:11434/v1")
        monkeypatch.setenv(settings_mod.ENV_MODEL, "local-model")
        llm = make_llm()
        assert isinstance(llm, OpenAICompatLLM) and llm.api_key == ""

    def test_settings_file_is_used(self, monkeypatch, tmp_path):
        self._clear(monkeypatch, tmp_path)
        settings_mod.save_settings({
            "base_url": "http://from-file/v1", "model": "file-model", "api_key": "file-key",
            "temperature": 0.6, "extra_body": {"top_k": 3},
        })
        llm = make_llm()
        assert (llm.base_url, llm.model, llm.api_key, llm.temperature, llm.extra_body) == (
            "http://from-file/v1", "file-model", "file-key", 0.6, {"top_k": 3},
        )

    def test_partial_config_raises_value_error(self, monkeypatch, tmp_path):
        self._clear(monkeypatch, tmp_path)
        monkeypatch.setenv(settings_mod.ENV_BASE_URL, "http://llm.example/v1")
        with pytest.raises(ValueError, match="配置不完整"):
            make_llm()
