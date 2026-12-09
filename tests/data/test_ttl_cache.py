"""线程安全 TTL 缓存(移植自 mootdxPlus)。"""

from __future__ import annotations

import pytest

from aquant.data import ttl_cache as mod
from aquant.data.ttl_cache import TTLCache


def test_basic_get_set_and_never_expire():
    c = TTLCache()
    c.set("a", 1, ttl=None)
    assert c.get("a") == 1
    assert c.get("missing", "default") == "default"
    assert c.info()["hits"] == 1 and c.info()["misses"] == 1


def test_expiry_uses_monotonic_clock(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    c = TTLCache(default_ttl=10)
    c.set("a", 1)
    assert c.get("a") == 1
    clock[0] = 111.0
    assert c.get("a") is None
    assert c.size == 0


def test_get_or_set_calls_factory_once():
    calls = []
    c = TTLCache()

    def factory():
        calls.append(1)
        return {"v": 1}

    assert c.get_or_set("k", factory) == {"v": 1}
    assert c.get_or_set("k", factory) == {"v": 1}
    assert len(calls) == 1


def test_invalid_ttl_and_key():
    with pytest.raises(ValueError):
        TTLCache(default_ttl=0)
    c = TTLCache()
    with pytest.raises(TypeError):
        c.set([], 1)
