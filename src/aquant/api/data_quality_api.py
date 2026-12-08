"""数据纪律 API:回测前质检报告 + 冻结快照管理。

把视频里的两道闸门做成可视化/可自动化端点:
- GET  /api/data/quality — 对当前 bundle 跑质量闸门(只读,不修改数据);
- GET  /api/data/snapshots — 已冻结快照清单(含哈希校验结果);
- POST /api/data/snapshots — 把当前 bundle 冻结成只读快照;
- GET  /api/data/snapshots/{name} — 单个快照的 manifest 内容。

质检与快照都是 Layer 2 能力,端点本身不触碰策略代码;查询端点只读档可用,
创建快照会写本地磁盘,声明为 readwrite。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from aquant.api.token_gate import require_mcp_token
from aquant.config.schema import default_bundle_path

router = APIRouter(
    prefix="/api/data",
    tags=["data-discipline"],
    dependencies=[Depends(require_mcp_token(scope="readonly"))],
)


class SnapshotRequest(BaseModel):
    name: str | None = Field(default=None, description="快照名;缺省按 as_of + 内容摘要生成")
    note: str = Field(default="", description="备注(写入 manifest)")


@router.get("/quality")
def data_quality(max_instruments: int | None = None) -> dict[str, Any]:
    """对当前 bundle 跑数据质检:返回结构化报告,错误项在回测时会被硬拦截。"""
    from aquant.data.quality import validate_bundle

    report = validate_bundle(default_bundle_path(), max_instruments=max_instruments)
    return {"bundle": str(default_bundle_path()), **report.to_dict()}


@router.get("/snapshots")
def data_snapshots() -> dict[str, Any]:
    """冻结快照清单(按创建时间排序),``valid`` 为哈希校验结果。"""
    from aquant.data.snapshot import list_snapshots

    items = list_snapshots()
    return {"snapshots": items, "count": len(items)}


@router.post("/snapshots", dependencies=[Depends(require_mcp_token(scope="readwrite"))])
def data_snapshot_create(req: SnapshotRequest) -> dict[str, Any]:
    """把当前 bundle 复制成只读快照;内容相同的快照幂等返回,内容冲突不覆盖。"""
    from aquant.data.snapshot import SnapshotError, create_snapshot, snapshot_info

    try:
        path = create_snapshot(default_bundle_path(), name=req.name, note=req.note)
    except (SnapshotError, OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    manifest = snapshot_info(path)
    return {
        "ok": True,
        "name": path.name,
        "path": str(path),
        "as_of": manifest.as_of if manifest else None,
        "digest": manifest.digest if manifest else None,
    }


@router.get("/snapshots/{name}")
def data_snapshot_detail(name: str) -> dict[str, Any]:
    """单个快照详情:manifest + 当前哈希校验结果。"""
    from aquant.data.snapshot import SnapshotError, load_snapshot, snapshot_info, verify_snapshot

    try:
        path = load_snapshot(name)
    except (SnapshotError, ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
    manifest = snapshot_info(path)
    return {
        "ok": True,
        "name": name,
        "path": str(path),
        "valid": verify_snapshot(path),
        "manifest": manifest.to_dict() if manifest else None,
    }
