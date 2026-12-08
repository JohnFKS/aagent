"""每日复盘、因子迭代与经验库 2.0 的确定性测试。"""
from __future__ import annotations

import pytest

from aquant.evolution.factor_ic import FactorObservation
from aquant.evolution.iteration import iterate_factors, propose_candidates
from aquant.evolution.knowledge import KnowledgeEntry, KnowledgeStore
from aquant.evolution.review import ReviewStore, build_review


def test_review_rules_are_hand_checkable():
    report = build_review(
        "2026-12-08",
        metrics={"sharpe": -1.0, "max_drawdown": 0.30, "turnover": 12.0, "trade_count": 0},
        factor_reports={"f1": {"status": "失效"}},
    )
    assert report.id.startswith("rv_20261208_")
    # 4 high(零成交/夏普/回撤/失效因子) ×0.15 + 1 medium(换手) ×0.08
    assert report.score == pytest.approx(max(0.0, 1.0 - 0.15 * 4 - 0.08))
    assert len(report.findings) == 5
    assert len(report.actions) == 5


def test_review_id_is_deterministic():
    a = build_review("2026-12-08", metrics={"sharpe": 1.0})
    b = build_review("2026-12-08", metrics={"sharpe": 1.0})
    assert a.id == b.id


def test_review_store_roundtrip(tmp_path):
    store = ReviewStore(tmp_path)
    report = build_review("2026-12-08", metrics={"sharpe": 1.0})
    store.save(report)
    assert store.get(report.id)["id"] == report.id
    assert store.list()[0]["id"] == report.id


def test_propose_candidates_from_review_and_failed_factor():
    review = build_review(
        "2026-12-08", metrics={"max_drawdown": 0.3, "turnover": 15.0},
    ).to_dict()
    reports = {"f1": {"status": "失效"}}
    proposals = propose_candidates(review, reports)
    names = {p.name for p in proposals}
    assert "f1_v2" in names
    assert "trend_guard60" in names
    assert "slow_ma30" in names


def test_iterate_factor_lifecycle():
    rows = []
    for day in range(1, 9):
        for i in range(4):
            rows.append(FactorObservation(
                date=f"2024-01-{day:02d}", oid=f"s{i}",
                value=float(i + 1), forward_return=-float(i + 1) / 100.0,
            ))
    result = iterate_factors(None, {"bad": rows})
    assert result["factor_reports"]["bad"]["status"] == "失效"
    assert "bad" in result["reject"]
    assert [p["name"] for p in result["proposals"]] == ["bad_v2"]
    assert result["candidates"]["bad_v2"]["status"] == "待验证"


def test_knowledge_store_search_and_kind_filter(tmp_path):
    store = KnowledgeStore(tmp_path)
    store.add(KnowledgeEntry(
        kind="expert", title="银行低估值偏好", content="偏好 PE 低于 10 的银行股",
        tags=["银行", "价值"], score=0.8,
    ))
    store.add({"kind": "failure", "title": "追高失败", "tags": ["动量"]})
    hits = store.search("银行 估值", tags=["银行"])
    assert hits and hits[0]["kind"] == "expert"
    assert all(item["kind"] == "failure" for item in store.search("追高", kinds=["failure"]))
    assert len(store.list(kind="expert")) == 1
