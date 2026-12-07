"""因子闭式自检:CI 可依赖的确定性门禁。"""

from aquant.factors.closed_form import run_factor_checks


def test_all_factor_checks_pass():
    result = run_factor_checks()
    assert result["all_passed"]
    assert len(result["checks"]) == 13
    assert all(c["pass"] for c in result["checks"])
    assert "13/13 通过" in result["report_md"]
