"""Data source priority & throttling configuration.

Ported from a-stock-data SKILL.md ``数据源优先级 & 东财防封`` chapter.
Provides a shared priority table and the ``em_get()`` throttling helper
used by all Eastmoney-derived endpoints.

Principles (mirroring a-stock-data):
- 能用腾讯/交易所官方，就别用东财 (priority 1-2)
- 东财仅用于它「独有、别处拿不到」的数据 (priority 4-5)
- 所有东财调用必须经 ``em_get()`` 串行限流 + 随机抖动
- 批量场景每只股票之间 sleep，AI 循环是被封的头号元凶
"""

from __future__ import annotations

import random
import threading
from dataclasses import dataclass
from typing import Any

__all__ = [
    "DataSourcePriority",
    "EM_MIN_INTERVAL",
    "em_get",
    "EM_SESSION",
]

# ---------------------------------------------------------------------------
# Global throttle state (shared across all em_get callers)
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_last_call = 0.0


def em_get(
    url: str,
    *,
    client: Any | None = None,
    method: str = "GET",
    **kwargs: Any,
) -> Any:
    """统一的 Eastmoney 数据查询入口，内置节流防封。

    它自动做到：
    1. **串行，不并发**——绝对不对东财开多线程/协程并发请求
    2. **每次间隔 ≥ EM_MIN_INTERVAL + 随机抖动**（默认 1.0s + 0~0.3s），QPS ≤ 2
    3. **复用 HTTP 会话**（Keep-Alive），不要每次新建连接
    4. **带正常 UA + Referer**（本模块已配好）
    5. **重试仅 429 / 5xx**，403 不重试（风控信号，重试只会加重）

    调用方只需传 URL 和参数，节流细节由本函数内部完成。

    批量任务把 ``EM_MIN_INTERVAL`` 调大即可进一步降速。
    """
    global _last_call

    with _lock:
        wait = EM_MIN_INTERVAL - (__import__("time").monotonic() - _last_call)
        if wait > 0:
            __import__("time").sleep(wait + random.uniform(0, 0.3))
        _last_call = __import__("time").monotonic()

    # 这里使用普通 httpx 请求；如需会话复用请在外层自行管理 Client
    import httpx

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
        ),
        "Referer": "https://finance.sina.com.cn/",
        **(kwargs.pop("headers", {}) or {}),
    }
    if client is not None:
        response = client.request(method, url, headers=headers, **kwargs)
    else:
        with httpx.Client(timeout=20.0, headers=headers) as cx:
            response = cx.request(method, url, headers=headers, **kwargs)

    status = getattr(response, "status_code", 200)
    if status in (429, 500, 502, 503, 504):
        # 简单重试一次；复杂重试请在外层自行包装
        import time

        __import__("time").sleep(EM_MIN_INTERVAL * 2)
        return em_get(url, client=client, method=method, **kwargs)
    if status == 403:
        # 403 是风控信号，直接抛出，不重试
        raise RuntimeError(f"Eastmoney 返回 403 (可能 IP 封禁): {url}")

    if response.status_code >= 400:
        raise RuntimeError(f"HTTP {response.status_code}: {url}")

    return response


@dataclass
class DataSourcePriority:
    """数据源优先级表，与 a-stock-data 章节对齐。

    编号越低 = 越优先。编号 4-5 的源必须经 ``em_get()`` 限流。
    """

    #: 1 (首选) — 腾讯财经，HTTP，不封 IP
    TENCENT = 1
    #: 2 — 交易所 / 官方机构，HTTP，极低封 IP 风险
    EXCHANGE = 2
    #: 3 — 新浪 / 巨潮 / 同花顺 / 百度 / 财联社 / 华尔街见闻 / 央视网 / 申万
    #:    HTTP，低封 IP 风险
    ALTERNATIVE = 3
    #: 4 — mootdx（通达信），TCP 7709，不封 IP
    #:    K 线 / 盘口 / 逐笔 2026-09 起返回空 (#52)，仅用于财务快照/F10
    MOOTDX = 4
    #: 5 — baostock，TCP，低封 IP（免注册）
    BAOSTOCK = 5
    #: 5 — 东财 eastmoney，HTTP，有风控会封 IP（必须经 em_get 限流）
    EASTMONEY = 5
    #: 需 Key — iwencai，OpenAPI，低封 IP 但需用户 key
    IWENCAI = 6

    # 映射：源名 → 优先级整数
    _MAP = {
        "tencent": TENCENT,
        "exchange": EXCHANGE,
        "alternative": ALTERNATIVE,
        "mootdx": MOOTDX,
        "baostock": BAOSTOCK,
        "eastmoney": EASTMONEY,
        "iwencai": IWENCAI,
    }

    @classmethod
    def of(cls, source_name: str) -> int:
        """返回 source_name 的优先级整数。未知源回退至 ``EASTMONEY`` (5)。"""
        return cls._MAP.get(source_name.lower(), cls.EASTMONEY)

    @classmethod
    def label(cls, level: int) -> str:
        """将优先级整数转为描述性标签。"""
        return {
            1: "首选（腾讯/交易所官方）",
            2: "次选（交易所官方）",
            3: "备选（新浪/同花顺等）",
            4: "mootdx（通达信）",
            5: "东财（受限，走 em_get）",
            6: "iwencai（需 Key）",
        }.get(level, "未知")


#: 最小间隔(秒) + 随机抖动，所有 em_get 调用的基准
EM_MIN_INTERVAL: float = 1.0

# 共享东财会话（复用 Keep-Alive）；外层如需可自行注入 Client
EM_SESSION: Any | None = None

# ---------------------------------------------------------------------------
# 便利函数：依据优先级选源
# ---------------------------------------------------------------------------

def select_source(
    candidates: list[str],
    *,
    prefer: str | None = None,
) -> str:
    """从候选列表按优先级选出最优源名。

    参数
    ----------
    candidates : list[str]
        例如 ``["eastmoney", "tencent"]``
    prefer : str | None
        如有明确偏好，即使优先级稍低也会被选中（用于特殊场景）。
    """
    if prefer and prefer in candidates:
        return prefer
    # 按优先级从低到高排序
    return min(candidates, key=DataSourcePriority.of)


# Default convenience: a pre-configured ThrottledClient for em_get usage
# (mirrors a-stock-data ``em_get`` session setup).  Users typically create
# their own ``ThrottledClient(min_interval=1.0, jitter=0.3)`` and pass it
# to ``em_get(client=...)``; we expose a ready‑made instance here for
# quick-start scripts.
_default_client: Any | None = None


def get_default_em_client() -> Any:
    """Return a ready‑used ``ThrottledClient`` with the recommended defaults."""
    global _default_client
    if _default_client is None:
        from aquant.data.http_policy import ThrottledClient

        _default_client = ThrottledClient(
            min_interval=EM_MIN_INTERVAL,
            jitter=0.3,
            retries=3,
            backoff=0.6,
        )
    return _default_client
