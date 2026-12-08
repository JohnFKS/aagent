"""策略决策组件(与回测核心解耦的纯函数)。"""

from aquant.strategy.allocation import (
    TIERS, TierSpec, nominal_tier_weights, three_tier_allocate, validate_allocation,
)
from aquant.strategy.selection import (
    DEFAULT_SELECTION_CONFIG, run_selection, score_industry, score_metric,
    screen_company, score_valuation, tier_of, timing_ok,
)
from aquant.strategy.templates import (
    generate_and_validate, generate_strategy_code, load_template_config,
)

__all__ = [
    "TIERS", "TierSpec", "nominal_tier_weights", "three_tier_allocate", "validate_allocation",
    "DEFAULT_SELECTION_CONFIG", "run_selection", "score_industry", "score_metric",
    "screen_company", "score_valuation", "tier_of", "timing_ok",
    "generate_and_validate", "generate_strategy_code", "load_template_config",
]
