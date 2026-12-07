"""三层仓位:档位区间、单票上限、现金残差与调仓换手率的手算复核。"""

from __future__ import annotations

import pytest

from aquant.strategy.allocation import (
    TIERS, nominal_tier_weights, three_tier_allocate, validate_allocation,
)


def pools(n_stable=6, n_growth=7, n_potential=6):
    return {
        "stable": [f"S{i}" for i in range(n_stable)],
        "growth": [f"G{i}" for i in range(n_growth)],
        "potential": [f"P{i}" for i in range(n_potential)],
    }


class TestThreeTierAllocate:
    def test_nominal_weights_inside_ranges(self):
        weights = nominal_tier_weights()
        assert set(weights) == set(TIERS)
        assert sum(weights.values()) == pytest.approx(1.0)
        for key, weight in weights.items():
            low, high = TIERS[key].target
            assert low <= weight <= high

    def test_full_pools_hand_calculated(self):
        result = three_tier_allocate(pools())
        assert result["violations"] == []
        assert result["cash"] == pytest.approx(0.0, abs=1e-6)
        assert result["tiers"]["stable"]["weight"] == pytest.approx(45 / 95)
        assert result["weights"]["S0"] == pytest.approx(45 / 95 / 6)
        assert result["weights"]["G0"] == pytest.approx(35 / 95 / 7)
        assert result["weights"]["P0"] == pytest.approx(15 / 95 / 6)
        assert result["allocated"] == pytest.approx(1.0, abs=1e-6)

    def test_small_pools_leave_cash_instead_of_overconcentration(self):
        result = three_tier_allocate(pools(1, 1, 1))
        assert result["weights"] == {"S0": 0.08, "G0": 0.06, "P0": 0.03}
        assert result["cash"] == pytest.approx(0.83)
        assert result["tiers"]["stable"]["cash_residual"] == pytest.approx(45 / 95 - 0.08)
        assert result["violations"] == []

    def test_rebalance_turnover_hand_calculated(self):
        result = three_tier_allocate(
            pools(1, 1, 1), current={"S0": 0.05, "D": 0.02}, rebalance=True
        )
        assert result["orders"] == {"D": -0.02, "G0": 0.06, "P0": 0.03, "S0": 0.03}
        assert result["turnover"] == pytest.approx(0.07)

    def test_tier_override_and_total_scaling(self):
        result = three_tier_allocate(
            pools(3, 3, 3), total=0.5,
            tier_weights={"stable": 0.45, "growth": 0.35, "potential": 0.20},
        )
        assert result["total"] == 0.5
        assert result["tiers"]["stable"]["target_weight"] == pytest.approx(0.225)
        assert result["violations"] == []
        with pytest.raises(ValueError):
            three_tier_allocate(pools(), tier_weights={"stable": 0.6})

    def test_empty_pool_and_invalid_total(self):
        result = three_tier_allocate({"stable": [], "growth": [], "potential": []})
        assert result["weights"] == {} and result["cash"] == 1.0
        with pytest.raises(ValueError):
            three_tier_allocate(pools(), total=0)


class TestValidateAllocation:
    def test_detects_per_name_breach(self):
        result = three_tier_allocate(pools(1, 1, 1))
        result["weights"]["S0"] = 0.12
        violations = validate_allocation(result)
        assert any("单票上限" in v for v in violations)
