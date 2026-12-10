"""HTTP 取数策略:串行节流 + 随机抖动 + 会话复用 + 有限重试(算法移植自 a-stock-data)。

来源:Simon Lin / @linsizhen, https://github.com/simonlin1212/a-stock-data,
Apache License 2.0(见 THIRD_PARTY_NOTICES.md)。原实现用 requests 模块级全局状态;
这里改为**每实例状态 + threading.Lock**,适合本项目的 FastAPI/MCP 并发服务。

关键纪律:
- 429 / 5xx 才重试;**403 不重试**(风控信号,重试只会加重);
- 任何非 2xx、连接失败都抛异常,绝不把 HTTP 失败变成"空数据";
- 重试次数有限,耗尽后抛错交给上层 fail-loud 流程。
"""

from __future__ import annotations

import random
import threading
import time
from typing import Any

import httpx

__all__ = ["HttpPolicyError", "ThrottledClient"]

_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
)
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class HttpPolicyError(RuntimeError):
    """HTTP 取数失败(含重试耗尽),不是"没有数据"。"""


class ThrottledClient:
    """每实例节流的 httpx 包装;``client`` 可注入用于离线测试。"""

    def __init__(
        self,
        *,
        min_interval: float = 1.0,
        jitter: float = 0.3,
        retries: int = 3,
        backoff: float = 0.6,
        headers: dict[str, str] | None = None,
        client: Any | None = None,
    ) -> None:
        if min_interval < 0 or retries < 0:
            raise ValueError("min_interval / retries 不能为负")
        self.min_interval = min_interval
        self.jitter = jitter
        self.retries = retries
        self.backoff = backoff
        self._client = client
        self._owns_client = client is None
        self._headers = {"User-Agent": _DEFAULT_UA, **(headers or {})}
        self._lock = threading.Lock()
        self._last_call = 0.0
        self.calls = 0

    def _client_obj(self) -> Any:
        if self._client is None:
            self._client = httpx.Client(timeout=20.0, headers=self._headers)
        return self._client

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        headers = {**self._headers, **(kwargs.pop("headers", None) or {})}
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            with self._lock:
                wait = self.min_interval - (time.monotonic() - self._last_call)
                if wait > 0:
                    time.sleep(wait + random.uniform(0, self.jitter))
                self._last_call = time.monotonic()
                self.calls += 1
                client = self._client_obj()
                try:
                    response = client.request(method, url, headers=headers, **kwargs)
                    status = getattr(response, "status_code", 200)
                    if status in _RETRYABLE_STATUS and attempt < self.retries:
                        last_exc = HttpPolicyError(f"HTTP {status}: {url}")
                    else:
                        if hasattr(response, "raise_for_status"):
                            response.raise_for_status()
                        return response
                except Exception as exc:  # noqa: BLE001 - 连接错误统一进入重试/失败
                    if attempt >= self.retries or getattr(exc, "response", None) is not None and getattr(
                        getattr(exc, "response", None), "status_code", 0
                    ) == 403:
                        raise HttpPolicyError(f"HTTP 请求失败({method} {url}):{exc}") from exc
                    last_exc = exc
            time.sleep(self.backoff * (2 ** attempt))
        raise HttpPolicyError(f"HTTP 请求重试 {self.retries} 次仍失败({method} {url}):{last_exc}")

    def get(self, url: str, **kwargs: Any) -> Any:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> Any:
        return self.request("POST", url, **kwargs)

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None
