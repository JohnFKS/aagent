"""LLM 客户端抽象层。

设计要点(ADR 5:LLM 可插拔,校验是硬门禁,LLM 无法绕过):
- ``LLMClient`` Protocol 定义统一接口,Agent 层只依赖协议;
- ``DeterministicLLM`` 无需网络的兜底实现,保证无 API Key 时整条编排管线可演示;
- ``OpenAICompatLLM`` 对接任意 OpenAI 兼容 /chat/completions 服务(同步 httpx),
  支持免鉴权端点、额外请求体、429/5xx 退避重试与 token 用量统计;
- ``UsageTrackedLLM`` 包裹任意客户端,统计一次任务内的调用次数与 token 用量。

配置统一由 ``aquant.config.llm_settings.resolve_llm_config`` 解析(网页设置优先,
其次环境变量 AQUANT_LLM_*);本模块不自行读环境变量。
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, runtime_checkable

import httpx

# 环境变量名与默认值的定义在 aquant.config.llm_settings(唯一事实来源);这里转出
# 便于沿用 `from aquant.agents.llm import ENV_BASE_URL` 的旧引用
from aquant.config.llm_settings import (
    AUTH_SCHEMES,
    DEFAULT_MAX_RETRIES,
    DEFAULT_TEMPERATURE,
    DEFAULT_TIMEOUT,
    ENV_API_KEY,
    ENV_AUTH_SCHEME,
    ENV_BASE_URL,
    ENV_MODEL,
    LLMConfig,
    LLMConfigError,
    resolve_llm_config,
)

# 会触发自动重试的 HTTP 状态:请求超时 / 限流 / 网关与上游瞬时故障;
# 其余 4xx(鉴权、参数、模型不存在等)重试只会放大故障,直接抛出
RETRY_STATUS = frozenset({408, 429, 500, 502, 503, 504})
BACKOFF_BASE_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 30.0

_DEFAULT_TARGET_PERCENT = 0.95  # 模板默认仓位(留现金缓冲)
_MIN_TARGET_PERCENT = 0.10
_MAX_TARGET_PERCENT = 0.95

# 确定性 LLM 的"评审角色"分派标记:系统提示词同时包含这两个词视为代码评审请求
_REVIEW_MARKERS = ("评审", "JSON")

# 兜底评审输出:合法 JSON,供 ReviewAgent 正常合并(演示编排用)
_REVIEW_JSON = (
    '{"findings": [{"rule": "llm.manual_review", "severity": "info", '
    '"message": "确定性兜底评审:未发现明显未来函数/外部数据/成本缺失问题,'
    '请以平台规则校验结论为准。"}]}'
)


class LLMAPIError(RuntimeError):
    """LLM 服务调用失败(网络不可达 / 上游错误码 / 响应不符合协议)。"""


@runtime_checkable
class LLMClient(Protocol):
    """LLM 客户端协议:给定系统提示词与用户消息,返回补全文案。"""

    def complete(self, system: str, user: str) -> str:
        """执行一次补全调用。"""
        ...


def _sleep(seconds: float) -> None:
    """退避等待(模块级间接层:测试可 monkeypatch 去掉真实等待)。"""
    time.sleep(seconds)


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    """解析 Retry-After 响应头(秒数或 HTTP 日期);缺失/非法返回 None。"""
    raw = (resp.headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return float(raw)
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())


def _normalize_usage(usage: Any) -> dict[str, int] | None:
    """上游 usage → {prompt_tokens, completion_tokens, total_tokens};无有效字段返回 None。

    兼容新旧两套列名(prompt_tokens/completion_tokens 与 input_tokens/output_tokens)。
    """
    if not isinstance(usage, dict):
        return None
    out: dict[str, int] = {}
    for target, keys in (
        ("prompt_tokens", ("prompt_tokens", "input_tokens")),
        ("completion_tokens", ("completion_tokens", "output_tokens")),
        ("total_tokens", ("total_tokens",)),
    ):
        for key in keys:
            value = usage.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[target] = int(value)
                break
    if "total_tokens" not in out and ("prompt_tokens" in out or "completion_tokens" in out):
        out["total_tokens"] = out.get("prompt_tokens", 0) + out.get("completion_tokens", 0)
    return out or None


class DeterministicLLM:
    """无网络的确定性兜底 LLM。

    行为约定(不解析自然语言,仅为演示编排管线):
    - 系统提示词是"代码评审"角色时,返回一段合法的评审 JSON;
    - 其余情况视为策略生成请求,忽略 user 的措辞差异,返回内置的双均线策略模板
      (模板符合平台校验:history_bars 取数、无外部数据、无墙钟时间);
    - 仅对 user 中出现的极简关键词做参数替换(如"仓位 80%" → 目标资金比例 0.8)。
    """

    _STRATEGY_TEMPLATE = '''"""双均线择时策略(平台兜底模板,目标仓位 {target_percent:.2f})。

模板已对齐平台四层校验:
- 信号只用 history_bars 截至当前 bar 的收盘价,无未来函数;
- 不访问外部数据、不使用墙钟时间,回测可复现;
- 不假设零成本:滑点/佣金/印花税/T+1/成交量限制由平台强制注入。
"""


def init(context):
    context.s1 = "000001.XSHE"
    context.fast = 5
    context.slow = 20
    context.target_percent = {target_percent}


def handle_bar(context, bar_dict):
    from rqalpha.const import POSITION_DIRECTION

    prices = history_bars(context.s1, context.slow + 2, "1d", "close")
    if prices is None or len(prices) < context.slow:
        return
    ma_fast = prices[-context.fast:].mean()
    ma_slow = prices[-context.slow:].mean()

    pos = context.portfolio.get_position(context.s1, POSITION_DIRECTION.LONG)
    if ma_fast > ma_slow and pos.quantity == 0:
        order_target_percent(context.s1, context.target_percent)
    elif ma_fast < ma_slow and pos.quantity > 0:
        order_target_percent(context.s1, 0.0)
'''

    def complete(self, system: str, user: str) -> str:
        """按角色分派输出(见类 docstring)。"""
        if all(marker in system for marker in _REVIEW_MARKERS):
            return _REVIEW_JSON
        return self._render_strategy(user)

    def _render_strategy(self, user: str) -> str:
        """渲染策略模板;仅从 user 中提取"资金比例"这一类极简参数。"""
        target = _DEFAULT_TARGET_PERCENT
        match = re.search(r"(\d{1,3})\s*%", user)
        if match:
            target = int(match.group(1)) / 100.0
        target = min(max(target, _MIN_TARGET_PERCENT), _MAX_TARGET_PERCENT)
        return self._STRATEGY_TEMPLATE.format(target_percent=target)


class OpenAICompatLLM:
    """OpenAI 兼容 /chat/completions 客户端(同步 httpx)。

    - auth_scheme 兼容不同开放平台的认证头差异:"bearer"(默认,OpenAI 标准)
      ``Authorization: Bearer <key>``;"api-key"(如 Dots API 等平台)``api-key: <key>``;
    - api_key 为空 = 免鉴权端点(本地 Ollama / LM Studio / vLLM 等),不附带认证头;
    - extra_body 原样并入请求体顶层,值为 null 表示从默认请求体删除该键
      (如 {"temperature": null} 适配不接受该参数的推理模型);
    - 网络错误与 408/429/5xx 自动重试 max_retries 次(指数退避,尊重 Retry-After)。
    """

    _AUTH_SCHEMES = AUTH_SCHEMES

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        model: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        auth_scheme: str = "bearer",
        max_retries: int = DEFAULT_MAX_RETRIES,
        *,
        temperature: float = DEFAULT_TEMPERATURE,
        extra_body: dict[str, Any] | None = None,
    ) -> None:
        if auth_scheme not in AUTH_SCHEMES:
            raise ValueError(f"auth_scheme 必须为 {AUTH_SCHEMES} 之一,收到 {auth_scheme!r}")
        if not str(base_url or "").strip():
            raise ValueError("base_url 不能为空")
        if not str(model or "").strip():
            raise ValueError("model 不能为空")
        self.base_url = base_url.rstrip("/")
        self.api_key = (api_key or "").strip()
        self.model = model
        self.timeout = timeout
        self.auth_scheme = auth_scheme
        self.max_retries = max(0, int(max_retries))  # 瞬时错误的自动重试次数
        self.temperature = temperature
        self.extra_body = dict(extra_body) if extra_body else None
        # 用量累计:calls = 逻辑调用次数,requests = 实际 HTTP 请求次数(含重试);
        # token 仅在上游返回 usage 时累计(见 complete_with_usage)
        self.usage: dict[str, int] = {
            "calls": 0, "requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
        }

    @classmethod
    def from_config(cls, config: LLMConfig) -> "OpenAICompatLLM":
        """由统一配置解析结果构造客户端。"""
        return cls(
            config.base_url, config.api_key, config.model,
            timeout=config.timeout, auth_scheme=config.auth_scheme, max_retries=config.max_retries,
            temperature=config.temperature, extra_body=config.extra_body,
        )

    def _build_payload(self, system: str, user: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.temperature,
        }
        for key, value in (self.extra_body or {}).items():
            if value is None:
                payload.pop(key, None)
            else:
                payload[key] = value
        return payload

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            return {}
        if self.auth_scheme == "api-key":
            return {"api-key": self.api_key}
        return {"Authorization": f"Bearer {self.api_key}"}

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(MAX_BACKOFF_SECONDS, retry_after)
        return min(MAX_BACKOFF_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))

    def complete(self, system: str, user: str) -> str:
        """执行一次补全调用(协议方法);用量见 ``usage`` 属性。"""
        return self.complete_with_usage(system, user)[0]

    def complete_with_usage(self, system: str, user: str) -> tuple[str, dict[str, int] | None]:
        """调用 /chat/completions,返回 (补全文案, 本次 usage 或 None)。

        任何失败都抛出带上下文的 LLMAPIError。网络类瞬时错误(超时/断连)与
        HTTP 408/429/5xx 自动重试 max_retries 次(间隔 2s/4s/…,上游给了 Retry-After
        则按它等待,上限 30s);其余 4xx 不重试(鉴权/参数类错误应由调用方感知)。
        """
        url = f"{self.base_url}/chat/completions"
        payload = self._build_payload(system, user)
        headers = self._headers()
        self.usage["calls"] += 1
        resp: httpx.Response | None = None
        for attempt in range(1, self.max_retries + 2):
            self.usage["requests"] += 1
            try:
                resp = httpx.post(url, json=payload, headers=headers, timeout=self.timeout)
            except httpx.HTTPError as exc:
                if attempt <= self.max_retries:
                    _sleep(self._backoff(attempt, None))
                    continue
                raise LLMAPIError(
                    f"LLM 请求失败(已重试 {self.max_retries} 次,{url}):{exc!r}"
                ) from exc
            if resp.status_code in RETRY_STATUS and attempt <= self.max_retries:
                _sleep(self._backoff(attempt, _retry_after_seconds(resp)))
                continue
            break
        assert resp is not None
        if resp.status_code >= 400:
            raise LLMAPIError(
                f"LLM 服务返回错误状态 {resp.status_code}({url}):{resp.text[:300]}"
            )
        try:
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMAPIError(
                f"LLM 响应不符合 OpenAI 兼容协议(缺少 choices[0].message.content):"
                f"{resp.text[:300]}"
            ) from exc
        usage = _normalize_usage(data.get("usage")) if isinstance(data, dict) else None
        if usage:
            for key, value in usage.items():
                self.usage[key] += value
        return content, usage


class UsageTrackedLLM:
    """包裹任意 LLMClient,统计一次任务(接口请求 / 一轮对话)内的 LLM 用量。

    - calls:逻辑调用次数(失败的调用也计,便于知道"这一步调了几次模型");
    - prompt_tokens / completion_tokens / total_tokens:仅当底层客户端上报 usage
      时累计(OpenAICompatLLM.complete_with_usage);DeterministicLLM 等没有用量
      概念时只统计 calls,token 恒为 0 且 tokens_reported=False。

    对 Agent 层而言它就是一个 LLMClient(结构化满足协议),不改变任何行为。
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls = 0
        self.usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        self.tokens_reported = False

    def complete(self, system: str, user: str) -> str:
        self.calls += 1
        with_usage = getattr(self._inner, "complete_with_usage", None)
        if callable(with_usage):
            text, usage = with_usage(system, user)
            if usage:
                self.tokens_reported = True
                for key, value in usage.items():
                    self.usage[key] = self.usage.get(key, 0) + int(value)
            return text
        return self._inner.complete(system, user)

    def summary(self) -> dict[str, Any]:
        """接口响应里的 llm_usage 字段(JSON 友好)。"""
        return {"calls": self.calls, **self.usage, "tokens_reported": self.tokens_reported}


def make_llm() -> LLMClient:
    """构造 LLM 客户端:配置由 resolve_llm_config 统一解析(网页设置优先,其次环境变量)。

    Base URL 与模型名都未配置 → DeterministicLLM 兜底;只配了一半 → LLMConfigError
    (ValueError 子类,信息可直接展示);API Key 可为空(免鉴权端点)。
    """
    config = resolve_llm_config()
    if config is None:
        return DeterministicLLM()
    return OpenAICompatLLM.from_config(config)


__all__ = [
    "AUTH_SCHEMES",
    "ENV_API_KEY",
    "ENV_AUTH_SCHEME",
    "ENV_BASE_URL",
    "ENV_MODEL",
    "LLMAPIError",
    "LLMClient",
    "LLMConfig",
    "LLMConfigError",
    "OpenAICompatLLM",
    "DeterministicLLM",
    "UsageTrackedLLM",
    "make_llm",
    "resolve_llm_config",
]
