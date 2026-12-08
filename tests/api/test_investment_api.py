"""投研决策与自进化 API 的端到端契约测试(无 token 闸门时开放)。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from aquant.api.main import app

CONFIG = {
    "universe": ["000001.XSHE"],
    "features": {"000001.XSHE": {"momentum": 0.5, "roe": 0.12, "pe_pct": 0.2}},
}


def test_strategy_from_config_endpoint():
    with TestClient(app) as client:
        resp = client.post("/api/strategy/from-config", json={"config": CONFIG})
    assert resp.status_code == 200
    data = resp.json()
    assert data["passed"] is True
    assert "def handle_bar" in data["code"]


def test_strategy_from_config_rejects_bad_config():
    with TestClient(app) as client:
        resp = client.post("/api/strategy/from-config", json={"config": {"features": {}}})
    assert resp.status_code == 422


def test_investment_decide_endpoint():
    features = {
        "a": {"momentum": 0.8, "policy": 0.9, "profit_growth": 0.8,
              "roe": 0.3, "pe_pct": 0.2},
    }
    with TestClient(app) as client:
        resp = client.post("/api/investment/decide", json={"features": features})
    assert resp.status_code == 200
    data = resp.json()
    assert data["final"]["role"] == "投资总监"
    assert "industry" in data["decisions"]


def test_evolution_review_and_list(tmp_path, monkeypatch):
    from aquant.evolution import review as review_module

    original = review_module.ReviewStore
    monkeypatch.setattr(review_module, "ReviewStore", lambda: original(tmp_path))
    with TestClient(app) as client:
        created = client.post("/api/evolution/review", json={
            "date": "2026-12-08", "metrics": {"sharpe": -1.0}, "save": True,
        })
        listed = client.get("/api/evolution/reviews")
    assert created.status_code == 200
    assert created.json()["id"].startswith("rv_")
    assert listed.status_code == 200


def test_evolution_iterate_endpoint():
    observations = {
        "f": [
            {"date": f"2024-01-{d:02d}", "oid": f"s{i}", "value": float(i + 1),
             "forward_return": float(i + 1) / 100.0}
            for d in range(1, 9) for i in range(4)
        ],
    }
    with TestClient(app) as client:
        resp = client.post("/api/evolution/iterate", json={"observations": observations})
    assert resp.status_code == 200
    assert resp.json()["factor_reports"]["f"]["status"] == "有效"


def test_evolution_distill_endpoint():
    trades = [{"日期": "2024-01-02", "代码": "000001.XSHE", "方向": "买入",
               "数量": 100, "价格": 10, "行业": "银行"}]
    with TestClient(app) as client:
        resp = client.post("/api/evolution/distill", json={
            "trades": trades, "notes": "偏好银行",
        })
    assert resp.status_code == 200
    assert resp.json()["profile"]["buy_count"] == 1


def test_knowledge_add_and_search(tmp_path, monkeypatch):
    from aquant.evolution import knowledge as knowledge_module

    store = knowledge_module.KnowledgeStore(tmp_path)
    monkeypatch.setattr(knowledge_module, "KnowledgeStore", lambda: store)
    with TestClient(app) as client:
        added = client.post("/api/knowledge", json={
            "kind": "expert", "title": "低估值银行", "tags": ["银行"], "score": 0.7,
        })
        found = client.get("/api/knowledge/search", params={"q": "银行", "tags": "银行"})
    assert added.status_code == 200
    assert found.status_code == 200 and found.json()["count"] >= 1
