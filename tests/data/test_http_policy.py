"""HTTP 取数策略:节流、有限重试、403 不重试(移植自 a-stock-data)。"""

from __future__ import annotations

import pytest

from aquant.data.http_policy import HttpPolicyError, ThrottledClient


class _Resp:
    def __init__(self, status=200, text="ok"):
        self.status_code = status
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HttpPolicyError(f"HTTP {self.status_code}")


class _Fake:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def request(self, method, url, **kwargs):
        self.calls += 1
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def test_success_without_sleep():
    c = ThrottledClient(min_interval=0, jitter=0, retries=2, client=_Fake([_Resp()]))
    assert c.get("https://example.com/x").text == "ok"
    assert c.calls == 1


def test_retries_on_429_then_success():
    fake = _Fake([_Resp(429), _Resp(503), _Resp(200, "done")])
    c = ThrottledClient(min_interval=0, jitter=0, retries=2, backoff=0, client=fake)
    assert c.get("https://example.com").text == "done"
    assert fake.calls == 3


def test_403_is_not_retried():
    err = HttpPolicyError("HTTP 403")
    err.response = type("R", (), {"status_code": 403})()
    fake = _Fake([err, _Resp(200)])
    c = ThrottledClient(min_interval=0, jitter=0, retries=3, backoff=0, client=fake)
    with pytest.raises(HttpPolicyError):
        c.get("https://example.com")
    assert fake.calls == 1


def test_retries_exhausted_raises():
    fake = _Fake([_Resp(500), _Resp(500), _Resp(500)])
    c = ThrottledClient(min_interval=0, jitter=0, retries=2, backoff=0, client=fake)
    with pytest.raises(HttpPolicyError):
        c.get("https://example.com")
    assert fake.calls == 3
