"""经验库 2.0:结构化投研知识中台(文件 + 标签/词面检索,可审计)。

存储成功/失败策略案例、有效因子、行业规律、高手经验与政策影响模板。
不引入向量数据库:平台定位是单机离线研究工具,词面 + 标签检索可复核、可回溯、
不依赖外部嵌入服务;需要语义扩展时可实现 SearchBackend 插件替换。
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = ["KnowledgeEntry", "KnowledgeStore", "KNOWLEDGE_KINDS"]


KNOWLEDGE_KINDS = (
    "success", "failure", "factor", "industry", "expert", "policy", "review",
)

_ASCII_TOKEN = re.compile(r"[a-z0-9]+")


@dataclass
class KnowledgeEntry:
    kind: str
    title: str
    content: str = ""
    tags: tuple[str, ...] = ()
    source: str = ""
    score: float = 0.5
    payload: dict[str, Any] = field(default_factory=dict)
    id: str = ""
    ts: str = ""

    def __post_init__(self) -> None:
        if self.kind not in KNOWLEDGE_KINDS:
            raise ValueError(f"未知知识类型 {self.kind!r};可用:{KNOWLEDGE_KINDS}")
        if not 0.0 <= float(self.score) <= 1.0:
            raise ValueError("score 必须在 [0,1]")
        if not self.id:
            object.__setattr__(self, "id", f"kn_{uuid.uuid4().hex[:12]}")
        if not self.ts:
            object.__setattr__(self, "ts", datetime.now().isoformat(timespec="seconds"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "kind": self.kind, "title": self.title,
            "content": self.content, "tags": list(self.tags),
            "source": self.source, "score": round(float(self.score), 10),
            "payload": dict(self.payload), "ts": self.ts,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "KnowledgeEntry":
        return cls(
            kind=str(data.get("kind") or "failure"),
            title=str(data.get("title") or ""),
            content=str(data.get("content") or ""),
            tags=tuple(str(t) for t in (data.get("tags") or [])),
            source=str(data.get("source") or ""),
            score=float(data.get("score", 0.5)),
            payload=dict(data.get("payload") or {}),
            id=str(data.get("id") or ""),
            ts=str(data.get("ts") or ""),
        )


def _tokens(text: str) -> set[str]:
    """ASCII 词 + 中文双字组:无需分词依赖,检索结果可用词面手工复核。"""
    lowered = text.lower()
    tokens = set(_ASCII_TOKEN.findall(lowered))
    chinese = re.findall(r"[\u4e00-\u9fff]+", lowered)
    for segment in chinese:
        tokens.update(segment[i:i + 2] for i in range(len(segment) - 1))
        if len(segment) == 1:
            tokens.add(segment)
    return tokens


class KnowledgeStore:
    def __init__(self, dir: str | Path | None = None) -> None:
        self.dir = Path(dir) if dir is not None else Path.home() / ".aquant" / "knowledge"

    def add(self, entry: KnowledgeEntry | Mapping[str, Any]) -> Path:
        item = entry if isinstance(entry, KnowledgeEntry) else KnowledgeEntry.from_dict(entry)
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{item.id}.json"
        path.write_text(
            json.dumps(item.to_dict(), ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        return path

    def _all(self) -> list[KnowledgeEntry]:
        if not self.dir.exists():
            return []
        entries: list[KnowledgeEntry] = []
        for path in self.dir.glob("kn_*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                try:
                    entries.append(KnowledgeEntry.from_dict(data))
                except ValueError:
                    continue
        return entries

    def list(self, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        entries = self._all()
        if kind:
            entries = [e for e in entries if e.kind == kind]
        entries.sort(key=lambda e: e.ts, reverse=True)
        return [e.to_dict() for e in entries[:limit]]

    def search(
        self,
        query: str,
        *,
        tags: Iterable[str] = (),
        kinds: Sequence[str] | None = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        """按「标签重叠 ×3 + 词面重叠 + 条目质量」排序,阈值公开可复核。"""
        query_tokens = _tokens(query)
        query_tags = set(tags or ())
        scored: list[tuple[float, KnowledgeEntry]] = []
        for entry in self._all():
            if kinds and entry.kind not in kinds:
                continue
            tag_overlap = len(query_tags & set(entry.tags))
            text_overlap = len(query_tokens & _tokens(entry.title + " " + entry.content))
            score = 3.0 * tag_overlap + float(text_overlap) + float(entry.score)
            if tag_overlap or text_overlap:
                scored.append((score, entry))
        scored.sort(key=lambda item: (item[0], item[1].ts), reverse=True)
        return [entry.to_dict() for _, entry in scored[:top_k]]
