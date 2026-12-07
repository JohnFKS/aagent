"""样本外前瞻收益:口径手算复核 + 幂等落盘 + 合成 bundle 端到端。"""

from __future__ import annotations

import pytest

from aquant.verify.forward import (
    SignalTracker,
    compute_forward_returns,
    load_bars_from_bundle,
    merge_forward,
    record_and_refresh,
)


def bars(dates_opens_closes):
    return [{"date": d, "open": o, "close": c} for d, o, c in dates_opens_closes]


class TestComputeForwardReturns:
    def test_hand_calculated_equal_weight_and_win_rate(self):
        signal = "2024-01-03"
        a = bars([
            ("2024-01-04", 10, 11), ("2024-01-05", 10.5, 12),
            ("2024-01-08", 11, 13), ("2024-01-09", 11.2, 14),
            ("2024-01-10", 11.5, 15), ("2024-01-11", 11.8, 16),
            ("2024-01-12", 12, 17),
        ])
        b = bars([
            ("2024-01-04", 20, 21), ("2024-01-05", 20, 22),
            ("2024-01-08", 20, 23),
        ])
        # 乱序输入 + 信号日之前的 bar 都必须被正确处理
        out = compute_forward_returns(
            signal, ["A", "A", "B"], {"A": list(reversed(a)), "B": b},
            horizons=(1, 5),
        )
        assert out["d1"] == {"n": 2, "avg": 7.5, "win": 100.0}
        # (15/10-1)=50%;B 只有 3 根 bar,D+5 未成熟 → 不计入
        assert out["d5"] == {"n": 1, "avg": 50.0, "win": 100.0}

    def test_maturity_uses_max_bars_suspended_stock_skipped(self):
        signal = "2024-01-03"
        full = bars([
            ("2024-01-04", 10, 11), ("2024-01-05", 10, 12),
            ("2024-01-08", 10, 13), ("2024-01-09", 10, 14),
        ])
        one = bars([("2024-01-04", 20, 19)])
        zero_open = bars([("2024-01-04", 0, 20), ("2024-01-05", 20, 21)])
        out = compute_forward_returns(
            signal, ["F", "S", "Z"],
            {"F": full, "S": one, "Z": zero_open},
            horizons=(1, 2, 3, 4),
        )
        assert set(out) == {"d1", "d2", "d3", "d4"}  # 成熟度由 F 的 4 根 bar 决定
        assert out["d1"]["n"] == 3  # S 参与;Z 首日停牌(open=0)顺延到下一交易日入场
        assert out["d2"]["n"] == 1  # 只有 F 有第 2 根
        assert out["d4"] == {"n": 1, "avg": 40.0, "win": 100.0}

    def test_no_future_bars_returns_empty(self):
        out = compute_forward_returns(
            "2024-01-10", ["A"],
            {"A": bars([("2024-01-09", 10, 11), ("2024-01-10", 11, 12)])},
        )
        assert out == {}

    def test_invalid_date_raises(self):
        with pytest.raises(ValueError):
            compute_forward_returns("2024/01/03", ["A"], {})


class TestMergeForward:
    def test_settled_horizon_never_rewritten(self):
        old = {"d1": {"n": 2, "avg": 7.5, "win": 100.0}}
        merged, changed = merge_forward(old, {
            "d1": {"n": 3, "avg": 99.0, "win": 0.0},
            "d5": {"n": 2, "avg": 3.0, "win": 50.0},
        })
        assert changed is True
        assert merged["d1"] == old["d1"]
        assert merged["d5"]["n"] == 2
        again, changed_again = merge_forward(merged, {"d5": {"n": 9}})
        assert changed_again is False and again == merged


class TestSignalTracker:
    def test_roundtrip_idempotent_and_survives_restart(self, tmp_path):
        store_dir = tmp_path / "forward"
        tracker = SignalTracker(store_dir)
        snap = tracker.record("sig1", "2024-01-03", ["000001.XSHE", "600519.XSHG"])
        assert snap["forward"] == {}
        series_map = {
            "000001.XSHE": bars([("2024-01-04", 10, 11), ("2024-01-05", 10, 12)]),
            "600519.XSHG": bars([("2024-01-04", 20, 19), ("2024-01-05", 20, 21)]),
        }
        refreshed = tracker.refresh("sig1", series_map)
        assert refreshed["forward"]["d1"]["avg"] == 2.5  # +10% / -5% → +2.5%
        assert refreshed["forward"]["d1"]["n"] == 2

        # 幂等:重复登记/重复 refresh 不改写已结算档位
        assert tracker.record("sig1", "2024-01-03", ["000001.XSHE", "600519.XSHG"]) == refreshed
        assert tracker.refresh("sig1", {"000001.XSHE": bars([("2024-01-04", 10, 999)])}) == refreshed
        with pytest.raises(ValueError):
            tracker.record("sig1", "2024-01-04", ["000001.XSHE", "600519.XSHG"])

        # 重启后可读
        restored = SignalTracker(store_dir)
        assert restored.get("sig1") == refreshed
        assert [s["id"] for s in restored.list()] == ["sig1"]
        assert restored.get("missing") is None
        with pytest.raises(KeyError):
            restored.refresh("missing", {})

    def test_rejects_unsafe_id(self, tmp_path):
        with pytest.raises(ValueError):
            SignalTracker(tmp_path).record("../escape", "2024-01-03", ["A"])


class TestBundleIntegration:
    def test_record_and_refresh_with_synthetic_bundle(self, tmp_path, synthetic_bundle, monkeypatch):
        monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(synthetic_bundle))
        tracker = SignalTracker(tmp_path / "forward")
        codes = list(load_bars_from_bundle(
            synthetic_bundle, ["000001.XSHE"], "2000-01-01"
        ))
        assert codes == ["000001.XSHE"]  # 只读取请求的标的
        snap = record_and_refresh(
            "synth", "2022-01-04", ["000001.XSHE"],
            source="unit-test", tracker=tracker,
        )
        assert set(snap["forward"]) == {"d1", "d5", "d10"}
        assert snap["forward"]["d10"]["n"] == 1
        assert all(-100 <= snap["forward"][k]["avg"] <= 1000 for k in snap["forward"])
        assert SignalTracker(tmp_path / "forward").get("synth") == snap

    def test_missing_bundle_raises_file_not_found(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            record_and_refresh(
                "x", "2024-01-03", ["000001.XSHE"],
                bundle_path=tmp_path / "absent", tracker=SignalTracker(tmp_path / "fwd"),
            )
