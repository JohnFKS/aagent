"""线程安全的单调时钟 TTL 缓存(算法移植自 mootdxPlus.cache.timed.TTLCache)。

来源:BiomancerGame/mootdxPlus(mootdx 0.11.7 fork),MIT License,
Copyright (c) 2017 mootdx。按本项目需要重写:只依赖标准库,严格校验 TTL/键,
不复制其全局可变状态与 pickle 缓存。

用于低频元数据(交易日历、最佳主机、合约清单)的进程内缓存;原始行情仍走
raw_store/duckdb_cache 的落盘层。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable
from typing import Any, TypeVar

__all__ = ["TTLCache"]

T = TypeVar("T")


class TTLCache:
    """带过期时间的字典;``ttl`` 单位为秒,``None`` 表示永不过期。"""

    def __init__(self, *, default_ttl: float | None = None) -> None:
        self._validate_ttl(default_ttl)
        self.default_ttl = default_ttl
        self._data: dict[Hashable, tuple[float | None, Any]] = {}
        self._lock = threading.RLock()
        self.hits = 0
        self.misses = 0

    @staticmethod
    def _validate_ttl(ttl: float | None) -> None:
        if ttl is not None and (not isinstance(ttl, (int, float)) or ttl <= 0):
            raise ValueError(f"ttl 必须为正数或 None,收到 {ttl!r}")

    @staticmethod
    def _validate_key(key: Hashable) -> None:
        if not isinstance(key, Hashable):
            raise TypeError(f"缓存键必须可哈希,收到 {type(key).__name__}")

    def get(self, key: Hashable, default: Any = None) -> Any:
        self._validate_key(key)
        with self._lock:
            item = self._data.get(key)
            if item is None:
                self.misses += 1
                return default
            expires, value = item
            if expires is not None and time.monotonic() >= expires:
                del self._data[key]
                self.misses += 1
                return default
            self.hits += 1
            return value

    def set(self, key: Hashable, value: Any, *, ttl: float | None = None) -> None:
        self._validate_key(key)
        ttl = self.default_ttl if ttl is None else ttl
        self._validate_ttl(ttl)
        expires = time.monotonic() + ttl if ttl is not None else None
        with self._lock:
            self._data[key] = (expires, value)

    def get_or_set(
        self, key: Hashable, factory: Callable[[], T], *, ttl: float | None = None
    ) -> T:
        cached = self.get(key)
        if cached is not None:
            return cached
        value = factory()  # 锁外计算,避免慢 loader 阻塞其它键
        self.set(key, value, ttl=ttl)
        return value

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self.hits = self.misses = 0

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._data)

    def info(self) -> dict[str, Any]:
        return {
            "size": self.size,
            "hits": self.hits,
            "misses": self.misses,
            "default_ttl": self.default_ttl,
        }
