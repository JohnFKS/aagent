"""可插拔因子引擎:纯函数、PIT 安全、配置化启停,不侵入回测核心。"""

from aquant.factors.base import BaseFactor, FactorInput
from aquant.factors.registry import FACTOR_TYPES, FactorRegistry

__all__ = ["BaseFactor", "FactorInput", "FactorRegistry", "FACTOR_TYPES"]
