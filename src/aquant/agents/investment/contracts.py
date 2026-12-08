"""投研 Agent 的结构化输出契约:评分 + 核心依据 + 风险提示。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = ["InvestmentDecision", "validate_decision", "DECISION_SCHEMA"]


DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["role", "score", "confidence", "evidence", "risks"],
    "properties": {
        "role": {"type": "string", "minLength": 1},
        "score": {"type": "number", "minimum": 0, "maximum": 1},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "evidence": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "payload": {"type": "object"},
    },
    "additionalProperties": False,
}


@dataclass(frozen=True)
class InvestmentDecision:
    role: str
    score: float
    confidence: float
    evidence: tuple[str, ...] = ()
    risks: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.role or not self.role.strip():
            raise ValueError("role 不能为空")
        if not 0.0 <= float(self.score) <= 1.0:
            raise ValueError(f"score 必须在 [0,1]:{self.score}")
        if not 0.0 <= float(self.confidence) <= 1.0:
            raise ValueError(f"confidence 必须在 [0,1]:{self.confidence}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "score": round(float(self.score), 10),
            "confidence": round(float(self.confidence), 10),
            "evidence": list(self.evidence),
            "risks": list(self.risks),
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "InvestmentDecision":
        return cls(
            role=str(data.get("role") or ""),
            score=float(data.get("score", 0.0)),
            confidence=float(data.get("confidence", 0.0)),
            evidence=tuple(str(x) for x in (data.get("evidence") or [])),
            risks=tuple(str(x) for x in (data.get("risks") or [])),
            payload=dict(data.get("payload") or {}),
        )


def validate_decision(data: Mapping[str, Any] | InvestmentDecision) -> InvestmentDecision:
    """校验 LLM/规则输出的 JSON;不合规直接抛 ValueError,杜绝自由文本混入。

    这里只做契约级校验(字段/类型/取值范围),不引 jsonschema 依赖,
    保证离线可用且错误信息可读。
    """
    if isinstance(data, InvestmentDecision):
        return data
    if not isinstance(data, Mapping):
        raise ValueError("Agent 输出必须是 JSON 对象")
    missing = [key for key in DECISION_SCHEMA["required"] if key not in data]
    if missing:
        raise ValueError(f"Agent 输出缺少必需字段:{missing}")
    extra = set(data) - set(DECISION_SCHEMA["properties"])
    if extra:
        raise ValueError(f"Agent 输出包含未知字段:{sorted(extra)}")
    for key in ("evidence", "risks"):
        if not isinstance(data.get(key), list):
            raise ValueError(f"{key} 必须是字符串数组")
    if not isinstance(data.get("payload", {}), Mapping):
        raise ValueError("payload 必须是对象")
    return InvestmentDecision.from_dict(data)
