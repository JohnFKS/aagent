"""回测数据快照:冻结加工层,回测只读快照,报告记下快照日期。

视频里的纪律:回测前把加工层复制到快照目录;回测只读快照;报告里记下快照日期。
现网 bundle 是**可变**目录(``extend.ensure_coverage`` 会重建并删除旧 bundle),
同一份回测结果无法复现"当时那份数据"。本模块把加工层冻结成不可变快照:

- 复制完成后逐文件记录 ``size + sha256``,manifest 里另存 ``as_of``(交易日历
  最大日,供报告记录快照日期)、UTC 创建时间、来源绝对路径与汇总 ``digest``;
- 数据文件 chmod ``0444``,回测侧即使拿到写权限也改不动;
- 所有读取入口(``load_snapshot`` / ``resolve_bundle_path``)先校验哈希,
  缺失/改动/多余文件一律 :class:`SnapshotError`,绝不静默用脏数据回测。

manifest 固定文件名 :data:`MANIFEST_NAME`,不参与自身的文件清单(否则无法自洽)。
``digest`` 口径:文件按相对路径排序,逐条 ``path\\0size\\0sha256\\n`` 以 UTF-8
拼接后 sha256。相对路径统一用 POSIX 分隔符,因此跨平台复制口径一致。

CLI::

    python -m aquant.data.snapshot create BUNDLE [--name N] [--root R] [--note T] [--json]
    python -m aquant.data.snapshot list [--root R] [--json]
    python -m aquant.data.snapshot verify NAME [--root R] [--json]

退出码:0 = 成功/校验通过,1 = 校验失败,2 = 参数或目录错误。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

__all__ = [
    "SnapshotError",
    "SnapshotManifest",
    "create_snapshot",
    "verify_snapshot",
    "load_snapshot",
    "list_snapshots",
    "resolve_bundle_path",
    "snapshot_info",
    "main",
]

MANIFEST_NAME = "snapshot.json"

_BUNDLE_ENV = "AQUANT_BUNDLE_PATH"
_SNAPSHOT_ENV = "AQUANT_BUNDLE_SNAPSHOT"
_CHUNK = 1024 * 1024
_FILE_MODE = 0o444  # 复制后的数据文件:只读,防止回测侧误写
_MANIFEST_MODE = 0o644  # manifest 保持可改(便于运维修正说明),但默认只读于 group/other


class SnapshotError(Exception):
    """快照不可用/校验失败/调用参数非法。"""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _files_digest(files: list[dict[str, Any]]) -> str:
    """对排序后的文件记录求摘要(口径见模块 docstring)。"""
    digest = hashlib.sha256()
    for rec in sorted(files, key=lambda item: str(item["path"])):
        digest.update(
            f'{rec["path"]}\0{int(rec["size"])}\0{rec["sha256"]}\n'.encode("utf-8")
        )
    return digest.hexdigest()


def _calendar_max(bundle: Path) -> str | None:
    """交易日历最大日 'YYYY-MM-DD';无日历/内容异常 → None。"""
    cal_file = bundle / "trading_dates.npy"
    if not cal_file.is_file():
        return None
    try:
        arr = np.load(cal_file, allow_pickle=False)
        if arr.size == 0:
            return None
        stamp = f"{int(np.max(arr)):08d}"
        if len(stamp) != 8:
            return None
        as_of = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
        datetime.strptime(as_of, "%Y-%m-%d")  # 非法日期不当作 as_of
        return as_of
    except Exception:  # noqa: BLE001 - 坏日历只影响快照日期标记,不影响复制
        return None


def _source_files(bundle: Path) -> list[tuple[Path, str]]:
    """列出 bundle 内可复制的普通文件 [(绝对路径, POSIX 相对路径)]。

    不跟随目录软链;文件软链指向 bundle 外部时直接跳过(绝不把外部文件
    带进快照)。源目录中的 ``snapshot.json`` 是保留名,拒绝复制以免覆盖 manifest。
    """
    root = bundle.resolve()
    found: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(bundle, followlinks=False):
        for name in list(dirnames):
            if (Path(dirpath) / name).is_symlink():
                dirnames.remove(name)
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_symlink():
                try:
                    path.resolve().relative_to(root)
                except ValueError:
                    continue  # 软链越过 bundle 边界:跳过
            if not path.is_file():
                continue
            rel = path.relative_to(bundle).as_posix()
            if rel == MANIFEST_NAME:
                raise SnapshotError(f"源 bundle 含保留文件名 {MANIFEST_NAME},无法建快照")
            found.append((path, rel))
    return sorted(found, key=lambda item: item[1])


def _hash_files(entries: list[tuple[Path, str]]) -> list[dict[str, Any]]:
    records = [
        {"path": rel, "size": path.stat().st_size, "sha256": _sha256_file(path)}
        for path, rel in entries
    ]
    return sorted(records, key=lambda rec: rec["path"])


def _validate_name(name: str) -> str:
    """快照名必须是简单目录名:拒绝绝对路径、'..' 与任何路径分隔符。"""
    if not isinstance(name, str) or not name or name in (".", ".."):
        raise SnapshotError(f"非法快照名 {name!r}:必须是简单目录名")
    if os.path.isabs(name) or "/" in name or "\\" in name or Path(name).name != name:
        raise SnapshotError(f"非法快照名 {name!r}:不允许路径分隔符或绝对路径")
    return name


def _snapshot_root(root: str | Path | None) -> Path:
    """快照根目录:默认 ~/.aquant/snapshots(每次调用读取 HOME,便于测试隔离)。"""
    return Path(root) if root is not None else Path.home() / ".aquant" / "snapshots"


def _reuse_or_raise(dest: Path, digest: str) -> Path:
    """目标已存在时:内容一致且校验通过 → 复用;否则报错(绝不覆盖)。"""
    existing = snapshot_info(dest)
    if existing is None:
        raise SnapshotError(f"快照目录已存在但不是有效快照:{dest}")
    if existing.digest != digest or not verify_snapshot(dest):
        raise SnapshotError(
            f"快照目录已存在且校验失败或与当前 bundle 不一致:{dest}"
            f"(快照 digest={existing.digest[:12]},当前 bundle digest={digest[:12]});"
            "请换新名称或删除旧快照后重建"
        )
    return dest


@dataclass
class SnapshotManifest:
    """一个冻结数据集的清单(序列化为 snapshot.json)。

    :param name: 快照名(= 目录名)
    :param created_at: ISO8601 UTC 创建时间,如 '2026-12-08T15:40:12Z'
    :param source: 来源 bundle 绝对路径
    :param as_of: 交易日历最大日 'YYYY-MM-DD',无日历时为 None
    :param files: [{path(相对), size(int), sha256(hex)}],按 path 排序
    :param digest: 对 files 求得的稳定摘要
    :param note: 人工说明,不参与 digest
    """

    name: str
    created_at: str
    source: str
    as_of: str | None
    files: list[dict[str, Any]] = field(default_factory=list)
    digest: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "created_at": self.created_at,
            "source": self.source,
            "as_of": self.as_of,
            "files": [dict(rec) for rec in self.files],
            "digest": self.digest,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SnapshotManifest:
        if not isinstance(data, dict):
            raise SnapshotError("快照 manifest 必须是 JSON 对象")
        try:
            files = [
                {
                    "path": str(rec["path"]),
                    "size": int(rec["size"]),
                    "sha256": str(rec["sha256"]),
                }
                for rec in data["files"]
            ]
            as_of = data.get("as_of")
            return cls(
                name=str(data["name"]),
                created_at=str(data["created_at"]),
                source=str(data["source"]),
                as_of=None if as_of is None else str(as_of),
                files=files,
                digest=str(data["digest"]),
                note=str(data.get("note", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SnapshotError(f"快照 manifest 字段缺失或格式错误:{exc}") from exc

    def write(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        target.chmod(_MANIFEST_MODE)
        return target

    @classmethod
    def read(cls, path: str | Path) -> SnapshotManifest:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise SnapshotError(f"快照 manifest 不可读:{path}:{exc}") from exc
        return cls.from_dict(data)


def create_snapshot(
    bundle_dir: str | Path,
    *,
    name: str | None = None,
    root: str | Path | None = None,
    note: str = "",
) -> Path:
    """把 bundle 复制成不可变快照,返回快照目录。

    已存在同名目录时:内容一致且校验通过则原样返回(幂等),否则抛
    :class:`SnapshotError`,绝不覆盖。默认名 = ``{as_of}_{digest[:8]}``;
    无交易日历时为 ``unknown_{digest[:8]}``。

    源 bundle 只读:本函数不写、不删、不 chmod 源文件。
    """
    source = Path(bundle_dir)
    if not source.is_dir():
        raise SnapshotError(f"bundle 目录不存在:{source}")
    source = source.resolve()
    if name is not None:
        name = _validate_name(name)

    entries = _source_files(source)
    files = _hash_files(entries)
    digest = _files_digest(files)
    as_of = _calendar_max(source)
    if name is None:
        name = f"{as_of or 'unknown'}_{digest[:8]}"

    base = _snapshot_root(root)
    dest = base / name
    if dest.exists():
        return _reuse_or_raise(dest, digest)

    base.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{name}.tmp-", dir=base))
    try:
        for path, rel in entries:
            target = tmp / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            target.chmod(_FILE_MODE)

        # 源在复制期间被改动 → 摘要对不上,宁可失败也不产出"半新半旧"快照
        if _hash_files([(tmp / rel, rel) for _, rel in entries]) != files:
            raise SnapshotError("源 bundle 在复制期间发生变化,请重试")

        manifest = SnapshotManifest(
            name=name,
            created_at=datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            source=str(source),
            as_of=as_of,
            files=files,
            digest=digest,
            note=note,
        )
        manifest.write(tmp / MANIFEST_NAME)

        if dest.exists():
            # 并发 create:以先落地的为准,清理自己的临时目录
            shutil.rmtree(tmp, ignore_errors=True)
            return _reuse_or_raise(dest, digest)
        os.rename(tmp, dest)  # 同目录内原子落地,不暴露半成品
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return dest


def verify_snapshot(snapshot_dir: str | Path) -> bool:
    """按 manifest 重算所有文件的 size/sha256,并检查缺失、多余与软链。

    manifest 不存在/损坏、digest 与文件清单不符,均返回 False。
    """
    root = Path(snapshot_dir)
    manifest_path = root / MANIFEST_NAME
    try:
        manifest = SnapshotManifest.read(manifest_path)
        expected: dict[str, tuple[int, str]] = {}
        for rec in manifest.files:
            rel = str(rec["path"])
            if rel in expected:  # 重复记录不是合法清单
                return False
            expected[rel] = (int(rec["size"]), str(rec["sha256"]))
        if _files_digest(manifest.files) != manifest.digest:
            return False

        actual: dict[str, tuple[int, str]] = {}
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            # 快照内不允许任何软链(包括目录软链):否则哈希口径可被越过
            if any((Path(dirpath) / d).is_symlink() for d in dirnames):
                return False
            for filename in filenames:
                path = Path(dirpath) / filename
                if path.is_symlink():
                    return False
                if path == manifest_path:  # manifest 不自校验
                    continue
                actual[path.relative_to(root).as_posix()] = (
                    path.stat().st_size,
                    _sha256_file(path),
                )
        return actual == expected
    except Exception:  # noqa: BLE001 - 校验函数对任何异常都只回答 False
        return False


def snapshot_info(path: str | Path) -> SnapshotManifest | None:
    """path 是快照目录则返回其 manifest,否则(含 manifest 损坏)返回 None。"""
    try:
        return SnapshotManifest.read(Path(path) / MANIFEST_NAME)
    except Exception:  # noqa: BLE001
        return None


def _resolve_snapshot_target(
    value: str, *, root: str | Path | None = None, require_valid: bool = True
) -> Path:
    """把名字或快照目录绝对路径解析为目录;非法/损坏时抛 SnapshotError。"""
    candidate = Path(value)
    if candidate.is_absolute():
        if not candidate.is_dir():
            raise SnapshotError(f"快照目录不存在:{candidate}")
        if require_valid and not verify_snapshot(candidate):
            raise SnapshotError(f"快照校验失败(文件缺失/改动/多余):{candidate}")
        return candidate
    path = _snapshot_root(root) / _validate_name(value)
    if not path.is_dir():
        raise SnapshotError(f"快照不存在:{path}")
    if require_valid and not verify_snapshot(path):
        raise SnapshotError(f"快照校验失败(文件缺失/改动/多余):{path}")
    return path


def load_snapshot(name: str, *, root: str | Path | None = None) -> Path:
    """按名字加载已校验快照;name 必须是简单目录名('..' 与绝对路径一律拒绝)。"""
    return _resolve_snapshot_target(_validate_name(name), root=root, require_valid=True)


def list_snapshots(*, root: str | Path | None = None) -> list[dict[str, Any]]:
    """列出根目录下所有可识别快照,按 created_at 升序。

    每项键:``name / as_of / created_at / source / digest / valid``。
    无 manifest 的子目录不算快照,直接跳过;有 manifest 但文件损坏的会列出且
    ``valid=False``。
    """
    base = _snapshot_root(root)
    if not base.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for child in base.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        manifest = snapshot_info(child)
        if manifest is None:
            continue
        rows.append(
            {
                "name": manifest.name,
                "as_of": manifest.as_of,
                "created_at": manifest.created_at,
                "source": manifest.source,
                "digest": manifest.digest,
                "valid": verify_snapshot(child),
            }
        )
    rows.sort(key=lambda row: (str(row["created_at"]), str(row["name"])))
    return rows


def resolve_bundle_path(bundle_path: str | Path | None = None) -> Path:
    """回测数据路径统一解析:快照环境变量优先,否则沿用原 bundle 口径。

    优先级:``AQUANT_BUNDLE_SNAPSHOT``(快照名或快照目录绝对路径) →
    显式 ``bundle_path`` → ``AQUANT_BUNDLE_PATH`` → ``~/.aquant/bundle``。
    本函数只解析,不创建任何目录。
    """
    snapshot = os.environ.get(_SNAPSHOT_ENV)
    if snapshot:
        return _resolve_snapshot_target(snapshot, require_valid=True)
    if bundle_path:
        return Path(bundle_path)
    env = os.environ.get(_BUNDLE_ENV)
    if env:
        return Path(env)
    return Path.home() / ".aquant" / "bundle"


def main(argv: list[str] | None = None) -> int:
    """CLI:create / list / verify;退出码 0 成功、1 校验失败、2 参数或目录错误。"""
    parser = argparse.ArgumentParser(
        prog="python -m aquant.data.snapshot",
        description="回测数据快照:冻结 bundle,逐文件哈希,只读校验",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create", help="复制 bundle 生成不可变快照")
    create_parser.add_argument("bundle", help="源 bundle 目录(只读,不会被修改)")
    create_parser.add_argument("--name", default=None, help="快照名(缺省 {as_of}_{digest8})")
    create_parser.add_argument("--root", default=None, help="快照根目录(缺省 ~/.aquant/snapshots)")
    create_parser.add_argument("--note", default="", help="写入 manifest 的说明")
    create_parser.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="以 JSON 输出"
    )

    list_parser = subparsers.add_parser("list", help="列出已有快照")
    list_parser.add_argument("--root", default=None, help="快照根目录")
    list_parser.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="以 JSON 输出"
    )

    verify_parser = subparsers.add_parser("verify", help="校验快照完整性")
    verify_parser.add_argument("name", help="快照名或快照目录绝对路径")
    verify_parser.add_argument("--root", default=None, help="快照根目录")
    verify_parser.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="以 JSON 输出"
    )

    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))

    try:
        if args.command == "create":
            path = create_snapshot(
                args.bundle, name=args.name, root=args.root, note=args.note
            )
            manifest = SnapshotManifest.read(path / MANIFEST_NAME)
            if as_json:
                print(json.dumps({"path": str(path), **manifest.to_dict()},
                                 ensure_ascii=False, indent=2))
            else:
                print(f"快照已创建:{path}")
                print(f"as_of={manifest.as_of}  digest={manifest.digest}")
            return 0

        if args.command == "list":
            rows = list_snapshots(root=args.root)
            if as_json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                for row in rows:
                    flag = "OK" if row["valid"] else "INVALID"
                    print(f"{row['name']}\tas_of={row['as_of']}\t{flag}")
            return 0

        # verify:名字/路径本身非法 → 2;内容损坏 → 1
        try:
            path = _resolve_snapshot_target(
                args.name, root=args.root, require_valid=False
            )
        except SnapshotError as exc:
            print(f"快照错误:{exc}", file=sys.stderr)
            return 2
        valid = verify_snapshot(path)
        if as_json:
            print(json.dumps({"name": path.name, "path": str(path), "valid": valid},
                             ensure_ascii=False, indent=2))
        else:
            print(f"快照校验{'通过' if valid else '失败'}:{path}")
        return 0 if valid else 1
    except SnapshotError as exc:
        print(f"快照错误:{exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"错误:{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
