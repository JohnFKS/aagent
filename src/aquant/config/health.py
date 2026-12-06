"""平台健康与数据就绪状态(REST /api/health、/api/health/data 与 MCP platform_health 共用)。

原则:
- /api/health 是唯一不过 token 闸门的端点 → 只输出布尔状态与版本号,不含 bundle
  路径、模型名、Base URL 等环境细节;
- /api/health/data(readonly 档)给出回测所需数据的就绪度:bundle 是否可用、交易日历
  范围与天数、标的数、距最近一个交易日的差距、是否为真实行情构建、自动扩展开关;
- 健康检查自身绝不抛异常:任何读取失败都降级为对应字段 None / ready=False。

"新鲜度"是近似判断:只跳过周末,不含交易所节假日;并假设当天 18 点后行情源才普遍
可得(此前以"前一个交易日"为应当覆盖到的最新一天)。
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from aquant import __version__
from aquant.compat import version_report

# 当天该时点之后,"最新一个交易日"才算今天
DATA_READY_HOUR = 18


def expected_last_trading_day(now: datetime | None = None) -> date:
    """bundle 应当覆盖到的最近一个交易日(跳过周末;不含交易所节假日,近似值)。"""
    now = now or datetime.now()
    day = now.date() if now.hour >= DATA_READY_HOUR else now.date() - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _trading_days(bundle: Path) -> int | None:
    try:
        import numpy as np

        return int(len(np.load(bundle / "trading_dates.npy")))
    except Exception:  # noqa: BLE001 - 健康检查不抛异常
        return None


def data_health(now: datetime | None = None) -> dict[str, Any]:
    """回测数据就绪度(只读;不触发任何在线拉取或 bundle 重建)。"""
    from aquant.config.schema import default_bundle_path
    from aquant.data.extend import _is_real_bundle, auto_extend_enabled, bundle_calendar
    from aquant.data.instruments import load_instruments

    now = now or datetime.now()
    bundle = default_bundle_path()
    expected = expected_last_trading_day(now)
    out: dict[str, Any] = {
        "bundle_path": str(bundle),
        "ready": False,
        "start": None,
        "end": None,
        "trading_days": None,
        "instruments": None,
        "real_market_data": None,
        "auto_extend": auto_extend_enabled(),
        "expected_through": expected.isoformat(),
        "days_behind": None,
        "fresh": None,
    }
    try:
        calendar = bundle_calendar(bundle)
        if calendar is not None:
            end = date.fromisoformat(calendar[1])
            behind = max(0, (expected - end).days)
            out.update(
                ready=True,
                start=calendar[0],
                end=calendar[1],
                trading_days=_trading_days(bundle),
                days_behind=behind,
                fresh=behind == 0,
            )
        out["instruments"] = len(load_instruments(bundle))
        if bundle.exists():
            # 与自动扩展同一判定口径:带元数据文件的才是真实行情构建的 bundle
            out["real_market_data"] = _is_real_bundle(bundle)
    except Exception:  # noqa: BLE001 - 健康检查不抛异常
        pass
    return out


def token_gate_enabled() -> bool:
    """token 闸门是否开启(配置了任一 token 环境变量即开启;与 token_gate 同口径)。"""
    return bool(
        os.environ.get("AQUANT_MCP_TOKENS", "").strip() or os.environ.get("AQUANT_MCP_TOKEN", "").strip()
    )


def service_health() -> dict[str, Any]:
    """服务健康(公开端点):版本号 + 各项就绪布尔状态,不含任何环境细节与密钥。"""
    from aquant.config.llm_settings import LLMConfigError, resolve_llm_config

    config, config_error = None, None
    try:
        config = resolve_llm_config()
    except LLMConfigError as exc:
        config_error = str(exc)
    return {
        "status": "ok",
        "version": __version__,
        "rqalpha": version_report(),
        "bundle_ready": bool(data_health()["ready"]),
        "llm_configured": config is not None,
        "llm_keyless": bool(config and config.keyless),
        "llm_config_error": config_error,
        "token_gate": token_gate_enabled(),
    }
