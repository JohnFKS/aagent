"""Layer 2:数据源注册表(可插拔源的统一入口)。

设计约束(见 ``docs/data-processing-conventions.md`` ADR-1):
- 真实价 + 单独累计 hfq 因子的**单一口径**由 :mod:`aquant.data.provider` 定义,
  本模块只负责"按名字造源",不掺任何业务逻辑;
- 六个调研来源中,只有 **Tushare(主力)+ Baostock(备份)** 会被默认接进回测管线,
  AKShare 作为补充/对比源, yfinance(海外)与 FRED(宏观 vintage)按显式需求使用,
  东方财富终端/Excel **没有公开 API,只做文档说明、不实现**(见模块尾注);
- **导入本模块绝不导入任何可选依赖**:所有工厂都是闭包,真正 import 发生在
  ``make_source()`` 调用时;构造/导入阶段也绝不发网络请求;
- 用 :func:`register_source` 可运行时覆盖或追加源(测试注入假源、用户自定义源)。

可选依赖缺失时错误里带 pip extra,例如 ``pip install 'aquant[baostock]'``。
Tushare / yfinance / FRED 只用 `httpx`(项目必需依赖),因此 ``requires=()``;
baostock / akshare / etf 才需要对应 extra。
"""

from __future__ import annotations

import importlib
import importlib.util
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

__all__ = [
    "SourceRegistryError",
    "SourceSpec",
    "register_source",
    "make_source",
    "available_sources",
    "source_requires",
]


class SourceRegistryError(ImportError):
    """未知数据源名,或数据源所需的可选依赖缺失。

    继承 ImportError 是为了让"缺依赖"既能被 ``except ImportError`` 捕获,
    又能被本项目的显式错误处理捕获。
    """


@dataclass(frozen=True)
class SourceSpec:
    """一条注册记录。``factory(**kwargs)`` 返回一个 BarSource 实现。"""

    name: str
    factory: Callable[..., Any]
    description: str = ""
    requires: tuple[str, ...] = ()


# pip extra -> 真正需要 import 的顶层模块(find_spec 只查存在性,不导入)
_EXTRA_MODULES: dict[str, tuple[str, ...]] = {
    "baostock": ("baostock",),
    "akshare": ("akshare",),
    "mootdx": ("mootdx",),
}

_REGISTRY: dict[str, SourceSpec] = {}


def _lazy_factory(module: str, attr: str) -> Callable[..., Any]:
    """返回一个惰性工厂:调用时才导入模块并实例化类。"""

    def factory(**kwargs: Any) -> Any:
        cls = getattr(importlib.import_module(module), attr)
        return cls(**kwargs)

    factory.__name__ = f"make_{attr}"
    factory.__qualname__ = factory.__name__
    return factory


def register_source(
    name: str,
    factory: Callable[..., Any],
    *,
    description: str = "",
    requires: tuple[str, ...] | list[str] | None = None,
) -> SourceSpec:
    """注册(或覆盖)一个数据源工厂。

    :param name: 唯一名字,如 ``'tushare'``;重复注册会覆盖旧记录(便于测试注入假源)
    :param factory: 可调用对象,签名 ``factory(**kwargs) -> BarSource``
    :param description: 供 ``available_sources()`` 展示的说明
    :param requires: 所需 pip extra 名(如 ``('akshare',)``);无可选依赖传 None
    """
    key = str(name).strip()
    if not key:
        raise ValueError("数据源名不能为空")
    if not callable(factory):
        raise TypeError(f"factory 必须可调用,实际:{factory!r}")
    spec = SourceSpec(
        name=key,
        factory=factory,
        description=str(description),
        requires=tuple(dict.fromkeys(str(r) for r in (requires or ()))),
    )
    _REGISTRY[key] = spec
    return spec


def _spec_of(name: str) -> SourceSpec:
    key = str(name)
    spec = _REGISTRY.get(key)
    if spec is None:
        names = ", ".join(sorted(_REGISTRY)) or "(空)"
        raise SourceRegistryError(
            f"未知数据源 {key!r};可用数据源:{names}。"
            f"请用 register_source() 注册新源,或检查拼写。"
        )
    return spec


def _check_requires(spec: SourceSpec) -> None:
    """检查可选依赖是否存在;只查模块存在性,不 import(避免副作用)。"""
    for extra in spec.requires:
        modules = _EXTRA_MODULES.get(extra, (extra.replace("-", "_"),))
        for module in modules:
            try:
                found = importlib.util.find_spec(module)
            except (ImportError, ValueError):
                found = None
            if found is None:
                raise SourceRegistryError(
                    f"数据源 {spec.name!r} 缺少可选依赖 {extra!r}(模块 {module!r})。"
                    f"请执行:pip install 'aquant[{extra}]'"
                )


def _inject_credentials(name: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    """按源名注入网页保存/环境变量的凭据(调用方显式传入的值始终优先)。"""
    if name not in ("tushare", "fred"):
        return kwargs
    from aquant.config.data_settings import resolve_credentials

    creds = resolve_credentials()
    kwargs = dict(kwargs)
    if name == "tushare" and not kwargs.get("token") and creds.tushare_token:
        kwargs["token"] = creds.tushare_token
    if name == "fred" and not kwargs.get("api_key") and creds.fred_api_key:
        kwargs["api_key"] = creds.fred_api_key
    return kwargs


def make_source(name: str, **kwargs: Any) -> Any:
    """按名字构造数据源。``kwargs`` 原样转给已注册工厂,凭据自动补入。"""
    spec = _spec_of(name)
    _check_requires(spec)
    kwargs = _inject_credentials(name, kwargs)
    try:
        return spec.factory(**kwargs)
    except ImportError as exc:
        hint = (
            f"请执行:pip install 'aquant[{', '.join(spec.requires)}]'"
            if spec.requires else "请检查依赖安装"
        )
        raise SourceRegistryError(
            f"数据源 {spec.name!r} 的依赖导入失败:{exc};{hint}"
        ) from exc


def available_sources() -> dict[str, dict[str, Any]]:
    """返回 ``{name: {'description': ..., 'requires': (...)}}``(按名字排序)。"""
    return {
        name: {"description": spec.description, "requires": spec.requires}
        for name, spec in sorted(_REGISTRY.items())
    }


def source_requires(name: str) -> tuple[str, ...]:
    """返回该数据源的 pip extra 元组;未知名字抛 :class:`SourceRegistryError`。"""
    return _spec_of(name).requires


# ---------------------------------------------------------------------------
# 预置源(工厂均为惰性 import;此处不触发任何可选依赖或网络)
# ---------------------------------------------------------------------------
register_source(
    "tushare",
    _lazy_factory("aquant.data.tushare_source", "TushareSource"),
    description="A股主力源:Tushare Pro HTTP API(需 TUSHARE_TOKEN)",
)
register_source(
    "baostock",
    _lazy_factory("aquant.data.baostock_source", "BaostockSource"),
    description="A股备份/对比源:Baostock(真实价+后复权因子派生)",
    requires=("baostock",),
)
register_source(
    "akshare",
    _lazy_factory("aquant.data.akshare_source", "AkshareSource"),
    description="A股补充源:AKShare(东财→新浪降级,仅供研究)",
    requires=("akshare",),
)
register_source(
    "etf",
    _lazy_factory("aquant.data.etf_source", "EtfSource"),
    description="ETF 源:AKShare 聚合(东财→新浪降级,需 fund_type)",
    requires=("akshare",),
)
register_source(
    "synthetic",
    _lazy_factory("aquant.data.synthetic_source", "SyntheticSource"),
    description="确定性合成数据(仅供管线自测/演示,禁止用作真实回测结论)",
)
register_source(
    "yfinance",
    _lazy_factory("aquant.data.yfinance_source", "YFinanceSource"),
    description="海外行情:Yahoo chart v8(美/港股,仅供研究)",
)
register_source(
    "fred",
    _lazy_factory("aquant.data.fred_source", "FredSource"),
    description="FRED 宏观数据(支持 vintage 回溯,防未来函数)",
)
register_source(
    "tdx",
    _lazy_factory("aquant.data.tdx_source", "TdxSource"),
    description="通达信数据源(财务快照+F10，K线已失效 #52；可选依赖 mootdxplus)",
    requires=("mootdx",),
)

# 东方财富终端 / Excel 导出:**无公开行情 API**,只能在人工导出 CSV 后用
# 本地文件或自有数仓接入(给工厂传本地数据),注册表不提供 'eastmoney'/'excel'
# 工厂 —— 虚构 API 会违反"不伪造数据"的口径约定。


def main(argv: list[str] | None = None) -> int:
    """CLI:``python -m aquant.data.sources`` 展示注册表(不导入可选依赖、不发网络)。"""
    import argparse
    import json

    parser = argparse.ArgumentParser(
        prog="python -m aquant.data.sources", description="查看可插拔数据源注册表"
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")
    args = parser.parse_args(argv)
    table = available_sources()
    if args.json:
        print(json.dumps(table, ensure_ascii=False, indent=2))
    else:
        print("可用数据源(先确定要什么,再决定装什么):")
        for name, spec in table.items():
            extra = f"  [需要 pip install 'aquant[{', '.join(spec['requires'])}]']" if spec["requires"] else ""
            print(f"  {name:<10} {spec['description']}{extra}")
        print("\n东方财富终端/Excel:无公开 API,只做人工导出查看,不进自动化流水线。")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
