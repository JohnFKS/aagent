"""YAML 配置 → 合规 RQAlpha 策略代码生成。

模板把「四步选股组件 + 因子引擎 + 三层仓位」接进现有 Agent / 回测管线:
- 生成的代码只 import 平台模块,只调用 history_bars / order_target_percent,
  不读写文件、不联网、不用墙钟时间,默认可直接过 Layer 1;
- 静态特征(行业/财务/估值)以 Python 字面量嵌入,未授权外部数据时可留空,
  由 price momentum / 均线 / RSI 等 bundle 可算特征驱动;
- 月度再平衡 + 日频信号:只在每月首个交易日按收盘信号重算目标权重,
  实际成交时点由策略的 T+1 开盘规则决定。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

import yaml

from aquant.strategy.selection import merge_selection_config
from aquant.validation.validator import validate_strategy

__all__ = ["load_template_config", "generate_strategy_code", "generate_and_validate"]


def load_template_config(source: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    """接受 YAML 文件路径、YAML 文本或已解析的 dict。"""
    if isinstance(source, Mapping):
        config = dict(source)
    else:
        text = str(source)
        looks_like_path = "\n" not in text and len(text) < 4096 and text.strip().endswith(
            (".yaml", ".yml")
        )
        if looks_like_path and Path(text).exists():
            config = yaml.safe_load(Path(text).read_text(encoding="utf-8")) or {}
        else:
            config = yaml.safe_load(text) or {}
    if not isinstance(config, dict):
        raise ValueError("策略模板配置顶层必须是映射")
    universe = config.get("universe") or []
    if not isinstance(universe, (list, tuple)) or not universe:
        raise ValueError("策略模板必须提供非空 universe(标的列表)")
    config["universe"] = [str(oid) for oid in universe]
    features = config.get("features") or {}
    if not isinstance(features, Mapping):
        raise ValueError("features 必须是 oid → 特征映射")
    config["features"] = {str(k): dict(v or {}) for k, v in features.items()}
    return config


_CODE_TEMPLATE = '''"""由 AQ-Platform 四步选股模板生成(行业→公司→估值→择时仓位)。

纯日频信号 + 月度再平衡;所有静态特征在生成时固化,不访问任何外部数据源。
"""
from aquant.factors.runtime import factor_value
from aquant.strategy.selection import run_selection

UNIVERSE = {universe!r}
FEATURES = {features!r}
SELECTION_CONFIG = {selection!r}


def init(context):
    context.pool = list(UNIVERSE)
    context.features = {{oid: dict(f) for oid, f in FEATURES.items()}}
    context.target = {{}}
    context.last_rebalance = None


def handle_bar(context, bar_dict):
    month = (context.now.year, context.now.month)
    if context.last_rebalance == month:
        return
    features = {{oid: dict(f) for oid, f in context.features.items()}}
    for oid in context.pool:
        f = features.get(oid)
        if f is None:
            continue
        closes = history_bars(oid, 70, "1d", "close")
        if closes is None or len(closes) < 25:
            f["timing_ok"] = False
            continue
        ma = factor_value("ma20", closes)
        rsi = factor_value("rsi14", closes)
        f["ma_signal"] = 1.0 if ma is not None and closes[-1] > ma else 0.0
        if rsi is not None:
            f["rsi"] = rsi
    plan = run_selection(features, SELECTION_CONFIG)
    target = plan.allocation["weights"]
    for oid, weight in target.items():
        order_target_percent(oid, weight)
    for oid in list(context.target):
        if oid not in target:
            order_target_percent(oid, 0.0)
    context.target = dict(target)
    context.last_rebalance = month
'''


def generate_strategy_code(source: str | Path | Mapping[str, Any]) -> str:
    """生成策略源码(可交给 /api/validate 与 /api/backtest)。"""
    cfg = load_template_config(source)
    selection = merge_selection_config(
        {k: v for k, v in cfg.items() if k not in ("universe", "features")}
    )
    return _CODE_TEMPLATE.format(
        universe=cfg["universe"],
        features=cfg["features"],
        selection=selection,
    )


def generate_and_validate(
    source: str | Path | Mapping[str, Any],
    *,
    start: str | None = None,
    end: str | None = None,
) -> dict[str, Any]:
    """生成 + Layer 1 校验一次完成,返回 code / verdict / summary。"""
    code = generate_strategy_code(source)
    run_config = None
    if start and end:
        from aquant.config.schema import build_run_config

        run_config = build_run_config(start, end)
    verdict = validate_strategy(code, run_config)
    return {
        "code": code,
        "verdict": verdict.to_dict(),
        "passed": not verdict.has_error,
    }
