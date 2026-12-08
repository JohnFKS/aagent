"""投研决策 / 自进化 / 知识库 API(插件式路由,不改回测核心)。

所有端点复用既有 token 闸门;生成代码仍必须过 Layer 1,任何「决策」只产出
结构化建议,不下单、不绕过四层校验。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from aquant.api.token_gate import require_mcp_token

__all__ = ["router"]


router = APIRouter(prefix="/api", tags=["investment"])


class StrategyConfigRequest(BaseModel):
    config: dict[str, Any] | str
    start: str | None = None
    end: str | None = None


class InvestmentDecideRequest(BaseModel):
    features: dict[str, dict[str, Any]] = Field(default_factory=dict)
    config: dict[str, Any] | None = None
    review: dict[str, Any] | None = None
    factor_reports: dict[str, Any] | None = None
    backtest: dict[str, Any] | None = None


class ReviewRequest(BaseModel):
    date: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    attribution: dict[str, Any] | None = None
    factor_reports: dict[str, Any] | None = None
    checklist: list[Any] | None = None
    save: bool = False


class IterateRequest(BaseModel):
    review: dict[str, Any] | None = None
    observations: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    thresholds: dict[str, float] | None = None


class DistillRequest(BaseModel):
    trades: list[dict[str, Any]] = Field(default_factory=list)
    notes: str = ""
    name: str = ""
    backtest: dict[str, Any] | None = None


class KnowledgeAddRequest(BaseModel):
    kind: str
    title: str
    content: str = ""
    tags: list[str] = Field(default_factory=list)
    source: str = ""
    score: float = 0.5
    payload: dict[str, Any] = Field(default_factory=dict)


@router.post(
    "/strategy/from-config",
    dependencies=[Depends(require_mcp_token(scope="readwrite"))],
)
def strategy_from_config(req: StrategyConfigRequest) -> dict[str, Any]:
    """YAML 配置 → 合规策略代码 + Layer 1 校验结果。"""
    from aquant.strategy.templates import generate_and_validate

    try:
        result = generate_and_validate(req.config, start=req.start, end=req.end)
    except ValueError as exc:
        from fastapi import HTTPException

        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "code": result["code"],
        "passed": result["passed"],
        "verdict": result["verdict"],
    }


@router.post(
    "/investment/decide",
    dependencies=[Depends(require_mcp_token(scope="readwrite"))],
)
def investment_decide(req: InvestmentDecideRequest) -> dict[str, Any]:
    """六角色投研决策:结构化 JSON,含分歧仲裁标记。"""
    from aquant.agents.investment import run_investment_decision

    return run_investment_decision(
        req.features,
        req.config,
        review=req.review,
        factor_reports=req.factor_reports,
        backtest=req.backtest,
    )


@router.post(
    "/evolution/review",
    dependencies=[Depends(require_mcp_token(scope="readwrite"))],
)
def evolution_review(req: ReviewRequest) -> dict[str, Any]:
    """规则化每日复盘;save=true 时落盘 ~/.aquant/reviews/。"""
    from aquant.evolution.review import ReviewStore, build_review

    report = build_review(
        req.date,
        metrics=req.metrics,
        attribution=req.attribution,
        factor_reports=req.factor_reports,
        checklist=req.checklist,
    )
    payload = report.to_dict()
    if req.save:
        path = ReviewStore().save(report)
        payload["path"] = str(path)
    return payload


@router.get(
    "/evolution/reviews",
    dependencies=[Depends(require_mcp_token(scope="readonly"))],
)
def evolution_reviews(limit: int = 50, kind: str | None = None) -> dict[str, Any]:
    """列出已保存的复盘产物(只读)。"""
    from aquant.evolution.review import ReviewStore

    items = ReviewStore().list(limit=limit)
    if kind:
        items = [item for item in items if item.get("kind") == kind]
    return {"reviews": items, "count": len(items)}


@router.post(
    "/evolution/iterate",
    dependencies=[Depends(require_mcp_token(scope="readwrite"))],
)
def evolution_iterate(req: IterateRequest) -> dict[str, Any]:
    """因子 IC 检验 + 自动迭代假设 +  promote/reject/observe 分流。"""
    from aquant.evolution.factor_ic import FactorObservation
    from aquant.evolution.iteration import iterate_factors

    observations = {
        name: [FactorObservation(**row) for row in rows]
        for name, rows in req.observations.items()
    }
    return iterate_factors(req.review, observations, thresholds=req.thresholds)


@router.post(
    "/evolution/distill",
    dependencies=[Depends(require_mcp_token(scope="readwrite"))],
)
def evolution_distill(req: DistillRequest) -> dict[str, Any]:
    """高手经验蒸馏:交割单 + 文字笔记 → 可复用规则与配置。"""
    from aquant.evolution.distillation import distill_expert

    return distill_expert(req.trades, req.notes, name=req.name, backtest=req.backtest)


@router.post(
    "/knowledge",
    dependencies=[Depends(require_mcp_token(scope="readwrite"))],
)
def knowledge_add(req: KnowledgeAddRequest) -> dict[str, Any]:
    """写入经验库 2.0 条目(成功/失败/因子/行业/高手/政策/复盘)。"""
    from aquant.evolution.knowledge import KnowledgeStore

    entry = {
        "kind": req.kind, "title": req.title, "content": req.content,
        "tags": req.tags, "source": req.source, "score": req.score,
        "payload": req.payload,
    }
    path = KnowledgeStore().add(entry)
    return {"ok": True, "path": str(path)}


@router.get(
    "/knowledge/search",
    dependencies=[Depends(require_mcp_token(scope="readonly"))],
)
def knowledge_search(
    q: str = "",
    tags: str = "",
    kind: str | None = None,
    top_k: int = 5,
) -> dict[str, Any]:
    """经验库语义式检索(标签 + 词面重叠,可手工复核)。"""
    from aquant.evolution.knowledge import KnowledgeStore

    items = KnowledgeStore().search(
        q, tags=[t for t in tags.split(",") if t],
        kinds=[kind] if kind else None, top_k=top_k,
    )
    return {"items": items, "count": len(items)}
