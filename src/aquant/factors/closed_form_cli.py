"""因子口径闭式自检 CLI:python -m aquant.factors.closed_form_cli。

退出码:全部通过 0,存在不一致 1(可用于 CI)。
"""
from __future__ import annotations

import argparse

from aquant.factors.closed_form import run_factor_checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aquant.factors.closed_form_cli",
        description="因子口径闭式自检:手算期望 vs 因子输出 + PIT 截断回归",
    )
    parser.parse_args(argv)
    result = run_factor_checks()
    print(result["report_md"])
    return 0 if result["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
