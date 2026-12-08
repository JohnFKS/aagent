"""因子注册表:YAML 配置化启停,新增因子只需注册类型,不改核心代码。"""
from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import Any, Mapping

import yaml

from aquant.factors.base import BaseFactor, FactorInput
from aquant.factors.fundamental import FinancialFieldFactor
from aquant.factors.technical import (
    MAFactor, MACDFactor, RSIFactor, RelativeStrengthFactor,
    VolatilityFactor, VolumeRatioFactor,
)

__all__ = ["FACTOR_TYPES", "FactorRegistry"]

FACTOR_TYPES: dict[str, type[BaseFactor]] = {
    cls.factor_type: cls for cls in (
        MAFactor, MACDFactor, RSIFactor, VolatilityFactor,
        VolumeRatioFactor, RelativeStrengthFactor, FinancialFieldFactor,
    )
}


class FactorRegistry:
    def __init__(self, factors: Mapping[str, BaseFactor] | None = None) -> None:
        self._factors: dict[str, BaseFactor] = dict(factors or {})

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "FactorRegistry":
        enabled = config.get("enabled") or {}
        if not isinstance(enabled, Mapping):
            raise ValueError("factors 配置 enabled 必须是映射(name → {type, params})")
        factors: dict[str, BaseFactor] = {}
        for name, spec in enabled.items():
            name = str(name)
            spec = spec or {}
            if not isinstance(spec, Mapping):
                raise ValueError(f"因子 {name} 配置必须是映射,收到 {type(spec).__name__}")
            ftype = str(spec.get("type") or "")
            if ftype not in FACTOR_TYPES:
                raise ValueError(f"未知因子类型 {ftype!r};可用:{sorted(FACTOR_TYPES)}")
            params = dict(spec.get("params") or {})
            params["name"] = name
            factors[name] = FACTOR_TYPES[ftype](**params)
        return cls(factors)

    @classmethod
    def from_yaml(cls, path: str | Path | None = None) -> "FactorRegistry":
        if path is not None:
            config = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        else:
            config = yaml.safe_load(
                resources.files("aquant.factors").joinpath("defaults.yaml").read_text("utf-8")
            ) or {}
        return cls.from_config(config)

    def get(self, name: str) -> BaseFactor | None:
        return self._factors.get(name)

    def describe(self) -> list[dict[str, Any]]:
        return [self._factors[name].describe() for name in sorted(self._factors)]

    def compute_all(self, data: FactorInput) -> dict[str, float | None]:
        """历史不足的因子返回 None,不影响其它因子(旁路语义)。"""
        return {name: factor(data) for name, factor in sorted(self._factors.items())}

    def __len__(self) -> int:
        return len(self._factors)
