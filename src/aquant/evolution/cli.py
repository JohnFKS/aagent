"""自进化工具链 CLI:因子检验 / 每日复盘 / 高手蒸馏。

示例::
    python -m aquant.evolution.cli ic --observations obs.json
    python -m aquant.evolution.cli review --date 2026-12-08 --metrics metrics.json --save
    python -m aquant.evolution.cli distill --trades trades.csv --notes notes.txt
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

from aquant.evolution.factor_ic import FactorObservation, evaluate_factor
from aquant.evolution.review import ReviewStore, build_review

__all__ = ["main"]


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _observations(data: Any) -> dict[str, list[FactorObservation]]:
    """接受 {factor: [observation dict]} 或扁平 observation 列表。"""
    if isinstance(data, dict):
        return {
            str(name): [FactorObservation(**row) for row in rows]
            for name, rows in data.items()
        }
    result: dict[str, list[FactorObservation]] = {}
    for row in data or []:
        row = dict(row)
        name = str(row.pop("factor", "unknown"))
        result.setdefault(name, []).append(FactorObservation(**row))
    return result


def _cmd_ic(args: argparse.Namespace) -> int:
    data = _load_json(args.observations)
    for name, rows in _observations(data).items():
        report = evaluate_factor(name, rows)
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _cmd_review(args: argparse.Namespace) -> int:
    metrics = _load_json(args.metrics) if args.metrics else {}
    factor_reports = _load_json(args.factors) if args.factors else {}
    checklist = _load_json(args.checklist) if args.checklist else []
    report = build_review(
        args.date, metrics=metrics, factor_reports=factor_reports, checklist=checklist,
    )
    if args.save:
        path = ReviewStore().save(report)
        print(f"复盘已保存:{path}")
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _cmd_distill(args: argparse.Namespace) -> int:
    from aquant.evolution.distillation import distill_expert

    notes = Path(args.notes).read_text(encoding="utf-8") if args.notes else ""
    with Path(args.trades).open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    result = distill_expert(rows, notes, name=args.name)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AQ-Platform 自进化工具链")
    sub = parser.add_subparsers(dest="command", required=True)

    ic = sub.add_parser("ic", help="因子 IC 检验")
    ic.add_argument("--observations", required=True, help="JSON 文件路径")
    ic.set_defaults(func=_cmd_ic)

    review = sub.add_parser("review", help="生成每日复盘")
    review.add_argument("--date", required=True)
    review.add_argument("--metrics")
    review.add_argument("--factors")
    review.add_argument("--checklist")
    review.add_argument("--save", action="store_true")
    review.set_defaults(func=_cmd_review)

    distill = sub.add_parser("distill", help="高手经验蒸馏")
    distill.add_argument("--trades", required=True, help="CSV 交割单")
    distill.add_argument("--notes", help="投资理念/复盘笔记文本")
    distill.add_argument("--name", default="")
    distill.set_defaults(func=_cmd_distill)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
