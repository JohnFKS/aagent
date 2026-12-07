"""回测准确性验证套件(闭式对照)测试:合成 bundle,不打网络。"""

from __future__ import annotations

import pytest

from aquant.verify.accuracy import run_accuracy_checks, sell_tax_rate


def test_sell_tax_rate_pit():
    """PIT 印花税率:2023-08-28 前千一、后万五。"""
    assert sell_tax_rate("2023-08-27") == 0.001
    assert sell_tax_rate("2023-08-28") == 0.0005
    assert sell_tax_rate("2024-06-28") == 0.0005


def test_accuracy_suite_all_passed(tmp_path, monkeypatch):
    """合成 bundle 上全流程自检:闭式手算与平台输出逐项一致。"""
    from aquant.data.bundle import build_bundle
    from aquant.data.synthetic_source import SyntheticSource

    src = SyntheticSource(n_instruments=2, start="2023-01-03", end="2023-03-31", seed=23)
    bundle = build_bundle([src], tmp_path / "bundle")
    monkeypatch.delenv("AQUANT_BUNDLE_PATH", raising=False)

    result = run_accuracy_checks(bundle_path=bundle, cash=1_000_000.0, shares=100)
    assert result["checks"], "应产出检查项"
    failed = [c for c in result["checks"] if not c["pass"]]
    assert result["all_passed"], f"存在未通过检查:{[(c['name'], c['expected'], c['actual']) for c in failed]}"
    # 关键闭式项确实验证到了
    names = {c["name"] for c in result["checks"]}
    assert any("买入价" in n for n in names)
    assert any("PIT" in n for n in names)
    assert any("期末总资产" in n for n in names)
    assert "准确性验证报告" in result["report_md"]


def test_accuracy_suite_missing_bundle_graceful(tmp_path):
    """bundle 缺失 → 优雅降级(可读报告,不抛异常)。"""
    result = run_accuracy_checks(bundle_path=tmp_path / "no-such-bundle")
    assert not result["all_passed"]
    assert "bundle 不可用" in result["report_md"]
    assert result["checks"] == []


def test_accuracy_suite_open_auction_checks(tmp_path):
    """T5:handle_bar 记信号 → 次日 open_auction 下单,按开盘价成交且不计滑点(闭式对照)。"""
    from aquant.data.bundle import build_bundle
    from aquant.data.synthetic_source import SyntheticSource
    from aquant.verify.accuracy import COMMISSION_MIN, _closed_form, _read_bundle

    src = SyntheticSource(n_instruments=2, start="2023-01-03", end="2023-06-30", seed=7)
    bundle = build_bundle([src], tmp_path / "bundle")
    cash, shares = 500_000.0, 100
    result = run_accuracy_checks(bundle_path=bundle, cash=cash, shares=shares)
    failed = [c for c in result["checks"] if not c["pass"]]
    assert result["all_passed"], f"存在未通过检查:{[(c['name'], c['expected'], c['actual']) for c in failed]}"

    names = [c["name"] for c in result["checks"]]
    assert sum(n.startswith("T5") for n in names) == 7

    # 手算:信号日(首个交易日)收盘后记录 → 次一交易日开盘买入、末日开盘卖出,滑点 0
    data = _read_bundle(bundle)
    oid = result["instrument"]
    days = [d for d in data["calendar"] if d in data["opens"][oid]]
    open_buy = data["opens"][oid][days[1]]
    open_sell = data["opens"][oid][days[-1]]
    exp = result["expected_open_auction"]
    assert exp["price_buy"] == pytest.approx(open_buy), "买入价 = 次日开盘价,不加滑点"
    assert exp["price_sell"] == pytest.approx(open_sell), "卖出价 = 末日开盘价,不减滑点"
    assert exp["commission_buy"] == COMMISSION_MIN  # 100 股 × 约 40 元 → 最低佣金 5 元
    tax = shares * open_sell * sell_tax_rate(days[-1])
    assert exp["tax_sell"] == pytest.approx(tax)
    final = cash - shares * open_buy - COMMISSION_MIN + shares * open_sell - exp["commission_sell"] - tax
    assert exp["final_cash"] == pytest.approx(final)

    # _closed_form 的滑点参数:默认 0.002(T2 的收盘成交口径),T5 传 0
    assert _closed_form(cash, shares, 10.0, 12.0, "2024-01-05")["price_buy"] == pytest.approx(10.02)
    assert _closed_form(cash, shares, 10.0, 12.0, "2024-01-05")["price_sell"] == pytest.approx(11.976)
    assert _closed_form(cash, shares, 10.0, 12.0, "2024-01-05", slippage=0.0)["price_sell"] == 12.0
    assert "T5 次日开盘成交" in result["report_md"]


def test_accuracy_suite_short_history_skips_t5_gracefully(tmp_path, monkeypatch):
    """只有 2 个交易日时切不出「信号日 / 次日开盘买入 / 之后开盘卖出」,T5 跳过且不报错。"""
    import aquant.verify.accuracy as accuracy
    from aquant.data.bundle import build_bundle
    from aquant.data.synthetic_source import SyntheticSource

    src = SyntheticSource(n_instruments=2, start="2023-01-03", end="2023-03-31", seed=11)
    bundle = build_bundle([src], tmp_path / "bundle")
    # 只让套件看到前 2 个交易日(bundle 本身保持完整,回测仍可取到行情)
    full = accuracy._read_bundle(bundle)
    two_days = set(full["calendar"][:2])
    trimmed = {
        **full,
        "calendar": full["calendar"][:2],
        "closes": {oid: {d: v for d, v in m.items() if d in two_days} for oid, m in full["closes"].items()},
        "opens": {oid: {d: v for d, v in m.items() if d in two_days} for oid, m in full["opens"].items()},
    }
    monkeypatch.setattr(accuracy, "_read_bundle", lambda _bundle: trimmed)
    result = run_accuracy_checks(bundle_path=bundle)
    assert result["all_passed"], [(c["name"], c["expected"], c["actual"]) for c in result["checks"] if not c["pass"]]
    assert result["expected_open_auction"] is None
    assert not [c for c in result["checks"] if c["name"].startswith("T5")]
    assert "T5 次日开盘成交" not in result["report_md"]
