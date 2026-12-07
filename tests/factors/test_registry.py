"""因子注册表:配置化启停、元数据、YAML 默认值与错误输入。"""

from __future__ import annotations

import pytest

from aquant.factors.base import FactorInput
from aquant.factors.registry import FACTOR_TYPES, FactorRegistry


class TestFactorRegistry:
    def test_from_config_compute_all(self):
        reg = FactorRegistry.from_config({
            "enabled": {
                "ma3": {"type": "ma", "params": {"window": 3}},
                "rsi3": {"type": "rsi", "params": {"period": 3}},
            }
        })
        assert len(reg) == 2
        values = reg.compute_all(FactorInput(close=[10, 11, 12, 13, 14]))
        assert values["ma3"] == pytest.approx(13)
        assert values["rsi3"] == 100
        assert {d["name"] for d in reg.describe()} == {"ma3", "rsi3"}

    def test_default_yaml_enables_core_factors(self):
        reg = FactorRegistry.from_yaml()
        assert {"ma5", "vol20", "rsi14", "macd", "vr20"} <= {
            d["name"] for d in reg.describe()
        }
        assert set(FACTOR_TYPES) >= {"ma", "rsi", "macd", "volatility", "volume_ratio", "relative_strength"}

    def test_custom_yaml(self, tmp_path):
        path = tmp_path / "factors.yaml"
        path.write_text(
            "enabled:\n  ma2:\n    type: ma\n    params: {window: 2}\n",
            encoding="utf-8",
        )
        reg = FactorRegistry.from_yaml(path)
        assert len(reg) == 1
        assert reg.get("ma2")(FactorInput(close=[10, 12])) == 11

    def test_invalid_configs_raise(self):
        with pytest.raises(ValueError):
            FactorRegistry.from_config({"enabled": {"x": {"type": "unknown"}}})
        with pytest.raises(ValueError):
            FactorRegistry.from_config({"enabled": ["ma5"]})
