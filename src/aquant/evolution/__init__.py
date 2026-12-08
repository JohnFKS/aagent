"""自进化与知识引擎:因子有效性检验 → 每日复盘 → 因子迭代 → 经验沉淀。

全部组件纯本地、确定性、离线可验证;不引入向量数据库或重型 ML 依赖,
语义检索用「标签 + 词面重叠」的可审计实现,符合平台「回测正确性优先」的定位。
"""
from aquant.evolution.factor_ic import FactorICReport, FactorObservation, evaluate_factor
from aquant.evolution.iteration import iterate_factors, propose_candidates
from aquant.evolution.knowledge import KnowledgeStore
from aquant.evolution.review import ReviewReport, build_review
from aquant.evolution.distillation import distill_expert, infer_profile, parse_trades

__all__ = [
    "FactorICReport", "FactorObservation", "evaluate_factor",
    "ReviewReport", "build_review", "iterate_factors", "propose_candidates",
    "KnowledgeStore", "parse_trades", "infer_profile", "distill_expert",
]
