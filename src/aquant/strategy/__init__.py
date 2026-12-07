"""策略决策组件(与回测核心解耦的纯函数)。"""

from aquant.strategy.allocation import (
    TIERS, TierSpec, nominal_tier_weights, three_tier_allocate, validate_allocation,
)

__all__ = [
    "TIERS", "TierSpec", "nominal_tier_weights", "three_tier_allocate", "validate_allocation",
]
