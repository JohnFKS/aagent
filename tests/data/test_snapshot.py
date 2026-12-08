"""回测数据快照模块测试(全离线,tmp_path)。

覆盖:默认命名/digest/as_of、manifest 往返、只读落地、幂等重建、哈希校验、
路径穿越防护、列表排序、环境变量解析优先级、CLI 退出码与模块入口。
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from aquant.data.snapshot import (
    MANIFEST_NAME,
    SnapshotError,
    SnapshotManifest,
    create_snapshot,
    list_snapshots,
    load_snapshot,
    main,
    resolve_bundle_path,
    snapshot_info,
    verify_snapshot,
)

DATES = np.array([20240102, 20240103, 20240104], dtype=np.int64)


@pytest.fixture()
def bundle(tmp_path: Path) -> Path:
    """最小 bundle:交易日历 + 两个普通数据文件。"""
    path = tmp_path / "bundle"
    path.mkdir()
    np.save(path / "trading_dates.npy", DATES)
    (path / "stocks.h5").write_bytes(b"stub-h5-content")
    (path / "bundle_meta.json").write_text(
        json.dumps({"reason": "unit-test"}), encoding="utf-8"
    )
    return path


@pytest.fixture()
def snap_root(tmp_path: Path) -> Path:
    return tmp_path / "snapshots"


def _manifest(snapshot: Path) -> SnapshotManifest:
    result = snapshot_info(snapshot)
    assert result is not None
    return result


def _tamper(path: Path, content: bytes) -> None:
    """数据文件是 0444;测试先临时放开写权限再恢复,模拟外部篡改。"""
    path.chmod(0o644)
    path.write_bytes(content)
    path.chmod(0o444)


def test_create_defaults_and_manifest(bundle: Path, snap_root: Path) -> None:
    snapshot = create_snapshot(bundle, root=snap_root)
    manifest = _manifest(snapshot)

    assert manifest.name == snapshot.name
    assert manifest.as_of == "2024-01-04"
    assert manifest.name == f"2024-01-04_{manifest.digest[:8]}"
    assert manifest.source == str(bundle.resolve())
    assert manifest.note == ""
    assert len(manifest.digest) == 64
    datetime.fromisoformat(manifest.created_at.replace("Z", "+00:00"))
    assert [row["path"] for row in manifest.files] == [
        "bundle_meta.json",
        "stocks.h5",
        "trading_dates.npy",
    ]
    for row in manifest.files:
        assert set(row) == {"path", "size", "sha256"}
        assert len(row["sha256"]) == 64
        assert row["size"] > 0
    assert {p.name for p in snapshot.iterdir()} == {
        "snapshot.json",
        "bundle_meta.json",
        "stocks.h5",
        "trading_dates.npy",
    }
    assert manifest.to_dict()["digest"] == manifest.digest
    assert verify_snapshot(snapshot) is True


def test_manifest_roundtrip_and_modes(tmp_path: Path) -> None:
    original = SnapshotManifest(
        name="sample",
        created_at="2026-12-08T15:40:12Z",
        source="/data/bundle",
        as_of="2024-01-04",
        files=[{"path": "a.bin", "size": 3, "sha256": "abc"}],
        digest="deadbeef",
        note="说明",
    )
    assert SnapshotManifest.from_dict(original.to_dict()) == original

    path = tmp_path / MANIFEST_NAME
    original.write(path)
    assert SnapshotManifest.read(path) == original
    assert json.loads(path.read_text(encoding="utf-8")) == original.to_dict()
    assert stat.S_IMODE(path.stat().st_mode) == 0o644

    with pytest.raises(SnapshotError, match="字段缺失|格式错误"):
        SnapshotManifest.from_dict({"name": "broken"})


def test_files_read_only_and_source_untouched(bundle: Path, snap_root: Path) -> None:
    src_files = [p for p in bundle.iterdir() if p.is_file()]
    before = {p.name: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) for p in src_files}

    snapshot = create_snapshot(bundle, root=snap_root, name="fixed", note="n")
    for row in _manifest(snapshot).files:
        mode = stat.S_IMODE((snapshot / row["path"]).stat().st_mode)
        assert mode == 0o444, row["path"]
    assert stat.S_IMODE((snapshot / MANIFEST_NAME).stat().st_mode) == 0o644

    after = {p.name: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) for p in src_files}
    assert after == before


def test_idempotent_create_and_mismatch(bundle: Path, snap_root: Path) -> None:
    first = create_snapshot(bundle, root=snap_root, name="fixed", note="first")
    second = create_snapshot(bundle, root=snap_root, name="fixed", note="second")
    assert first == second
    assert _manifest(second).note == "first"  # 幂等:保留首次落地的 manifest
    assert verify_snapshot(second) is True

    _tamper(second / "stocks.h5", b"changed")
    with pytest.raises(SnapshotError, match="校验失败|不一致"):
        create_snapshot(bundle, root=snap_root, name="fixed")

    # 源内容变化后同样拒绝复用旧快照
    other = bundle.parent / "changed-bundle"
    other.mkdir()
    np.save(other / "trading_dates.npy", DATES)
    (other / "stocks.h5").write_bytes(b"different")
    (other / "bundle_meta.json").write_text("{}", encoding="utf-8")
    with pytest.raises(SnapshotError, match="不一致|校验失败"):
        create_snapshot(other, root=snap_root, name="fixed")


def test_verify_detects_damage(bundle: Path, snap_root: Path) -> None:
    snapshot = create_snapshot(bundle, root=snap_root)
    assert verify_snapshot(snapshot) is True

    _tamper(snapshot / "stocks.h5", b"tampered")
    assert verify_snapshot(snapshot) is False
    _tamper(snapshot / "stocks.h5", b"stub-h5-content")
    assert verify_snapshot(snapshot) is True

    extra = snapshot / "extra.json"
    extra.write_text("{}", encoding="utf-8")
    assert verify_snapshot(snapshot) is False
    extra.unlink()
    assert verify_snapshot(snapshot) is True

    (snapshot / "bundle_meta.json").unlink()
    assert verify_snapshot(snapshot) is False

    (snapshot / MANIFEST_NAME).write_text("{broken", encoding="utf-8")
    assert verify_snapshot(snapshot) is False
    assert snapshot_info(snapshot) is None
    assert verify_snapshot(snap_root / "does-not-exist") is False


def test_load_snapshot_valid_and_traversal(bundle: Path, snap_root: Path) -> None:
    snapshot = create_snapshot(bundle, root=snap_root, name="good")
    assert load_snapshot("good", root=snap_root) == snapshot

    _tamper(snapshot / "stocks.h5", b"bad")
    with pytest.raises(SnapshotError, match="校验失败"):
        load_snapshot("good", root=snap_root)

    for bad in ("../other", "/tmp/other", "a/b", ".", "..", "", "sub\\evil"):
        with pytest.raises(SnapshotError, match="非法快照名"):
            load_snapshot(bad, root=snap_root)
    with pytest.raises(SnapshotError, match="不存在"):
        load_snapshot("missing", root=snap_root)


def test_list_snapshots_sorted_by_created_at(bundle: Path, snap_root: Path,
                                             tmp_path: Path) -> None:
    first = create_snapshot(bundle, root=snap_root, name="a")
    second = create_snapshot(bundle, root=snap_root, name="b")
    for snapshot, created_at in ((first, "2026-01-02T00:00:00Z"),
                                 (second, "2026-01-03T00:00:00Z")):
        manifest = _manifest(snapshot)
        manifest.created_at = created_at
        manifest.write(snapshot / MANIFEST_NAME)

    rows = list_snapshots(root=snap_root)
    assert [row["name"] for row in rows] == ["a", "b"]
    assert set(rows[0]) == {"name", "as_of", "created_at", "source", "digest", "valid"}
    assert rows[0]["as_of"] == "2024-01-04"
    assert all(row["valid"] for row in rows)

    _tamper(second / "stocks.h5", b"bad")
    rows = list_snapshots(root=snap_root)
    assert [row["valid"] for row in rows] == [True, False]
    assert list_snapshots(root=tmp_path / "empty-root") == []


def test_resolve_bundle_path_precedence(bundle: Path, tmp_path: Path,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AQUANT_BUNDLE_SNAPSHOT", raising=False)
    monkeypatch.delenv("AQUANT_BUNDLE_PATH", raising=False)

    assert resolve_bundle_path() == home / ".aquant" / "bundle"
    assert not (home / ".aquant" / "bundle").exists()  # 只解析,不创建
    assert resolve_bundle_path(bundle) == bundle

    monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(bundle))
    assert resolve_bundle_path() == bundle

    snapshot = create_snapshot(bundle)  # 默认根 = HOME/.aquant/snapshots
    monkeypatch.setenv("AQUANT_BUNDLE_SNAPSHOT", snapshot.name)
    assert resolve_bundle_path() == snapshot
    assert resolve_bundle_path(tmp_path / "ignored") == snapshot  # 快照优先
    monkeypatch.setenv("AQUANT_BUNDLE_SNAPSHOT", str(snapshot))
    assert resolve_bundle_path() == snapshot

    _tamper(snapshot / "stocks.h5", b"bad")
    with pytest.raises(SnapshotError, match="校验失败"):
        resolve_bundle_path()
    monkeypatch.setenv("AQUANT_BUNDLE_SNAPSHOT", "missing")
    with pytest.raises(SnapshotError, match="不存在"):
        resolve_bundle_path()


def test_snapshot_info_non_snapshot(tmp_path: Path, bundle: Path,
                                    snap_root: Path) -> None:
    assert snapshot_info(tmp_path) is None
    assert snapshot_info(bundle) is None
    snapshot = create_snapshot(bundle, root=snap_root)
    assert snapshot_info(snapshot).digest == _manifest(snapshot).digest


def test_symlinks_outside_bundle_not_copied(tmp_path: Path, snap_root: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("secret", encoding="utf-8")

    source = tmp_path / "bundle-with-links"
    source.mkdir()
    np.save(source / "trading_dates.npy", DATES)
    (source / "ok.txt").write_text("ok", encoding="utf-8")
    (source / "link.txt").symlink_to(outside)
    (source / "linkdir").symlink_to(outside_dir, target_is_directory=True)

    snapshot = create_snapshot(source, root=snap_root, name="links")
    assert {row["path"] for row in _manifest(snapshot).files} == {
        "trading_dates.npy",
        "ok.txt",
    }
    assert not (snapshot / "link.txt").exists()
    assert not (snapshot / "linkdir").exists()
    assert verify_snapshot(snapshot) is True


def test_as_of_none_without_calendar(tmp_path: Path, snap_root: Path) -> None:
    source = tmp_path / "no-calendar"
    source.mkdir()
    (source / "stocks.h5").write_bytes(b"data")
    snapshot = create_snapshot(source, root=snap_root)
    manifest = _manifest(snapshot)
    assert manifest.as_of is None
    assert snapshot.name.startswith("unknown_")
    assert verify_snapshot(snapshot) is True


def test_cli_create_list_verify(bundle: Path, tmp_path: Path,
                                capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "cli-snapshots"
    assert main(["create", str(bundle), "--name", "cli", "--root", str(root),
                 "--note", "n", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["name"] == "cli"
    assert payload["note"] == "n"
    assert payload["path"] == str(root / "cli")

    assert main(["--json", "list", "--root", str(root)]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["name"] for row in rows] == ["cli"]

    assert main(["verify", "cli", "--root", str(root), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True

    _tamper(root / "cli" / "stocks.h5", b"bad")
    assert main(["verify", "cli", "--root", str(root)]) == 1
    captured = capsys.readouterr()
    assert "校验失败" in captured.out + captured.err

    assert main(["verify", "missing", "--root", str(root)]) == 2
    assert main(["create", str(tmp_path / "nope"), "--root", str(root)]) == 2
    captured = capsys.readouterr()
    assert captured.err


def test_module_entrypoint(bundle: Path, tmp_path: Path) -> None:
    root = tmp_path / "sub-snapshots"
    env = os.environ.copy()
    env.pop("AQUANT_BUNDLE_SNAPSHOT", None)
    env.pop("AQUANT_BUNDLE_PATH", None)
    env["HOME"] = str(tmp_path / "home")
    cmd = [sys.executable, "-m", "aquant.data.snapshot", "create", str(bundle),
           "--root", str(root), "--json"]
    result = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["as_of"] == "2024-01-04"

    cmd = [sys.executable, "-m", "aquant.data.snapshot", "verify", payload["name"],
           "--root", str(root)]
    result = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)
    assert result.returncode == 0, result.stderr

    listed = subprocess.run(
        [sys.executable, "-m", "aquant.data.snapshot", "list", "--root", str(root),
         "--json"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert listed.returncode == 0, listed.stderr
    rows = json.loads(listed.stdout)
    assert [row["name"] for row in rows] == [payload["name"]]
    assert rows[0]["digest"] == payload["digest"]
