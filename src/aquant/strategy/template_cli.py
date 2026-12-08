"""四步选股模板 CLI:配置 → 策略代码 → Layer 1 校验报告。

用法::
    python -m aquant.strategy.template_cli strategies/templates/four_step_demo.yaml
    python -m aquant.strategy.template_cli demo.yaml --out /tmp/strategy.py --start 2024-01-02 --end 2024-06-28
"""
from __future__ import annotations

import argparse
from pathlib import Path

from aquant.strategy.templates import generate_and_validate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="四步选股模板 → 合规策略代码")
    parser.add_argument("config", help="YAML 模板路径")
    parser.add_argument("--out", help="把生成的策略代码写入文件")
    parser.add_argument("--start", help="回测起始日(用于配置 lint)")
    parser.add_argument("--end", help="回测结束日(用于配置 lint)")
    args = parser.parse_args(argv)

    result = generate_and_validate(Path(args.config), start=args.start, end=args.end)
    if args.out:
        Path(args.out).write_text(result["code"], encoding="utf-8")
    verdict = result["verdict"]
    findings = verdict.get("findings") or []
    print(f"Layer 1: {'PASS' if result['passed'] else 'FAIL'}  "
          f"(errors={verdict.get('error_count', 0)}, warnings={verdict.get('warning_count', 0)})")
    for finding in findings:
        print(f"  [{finding.get('severity')}] {finding.get('rule')}: {finding.get('message')}")
    if args.out:
        print(f"策略代码已写入 {args.out}")
    else:
        print("\n" + result["code"])
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
