"""前端静态托管(SPA fallback)安全测试:静态文件只能来自 frontend/dist 目录。

回归来源:SPA fallback 原先把 URL 路径直接拼到 dist 后面再做 ``is_file()``,既不解析
``..`` 也不拒绝绝对路径 —— 请求 ``/..%2F..%2Fetc%2Fpasswd`` 或 ``/%2Fetc%2Fpasswd``
即可读到服务器进程有权限读取的任意文件(包括存有 LLM 明文密钥的
~/.aquant/llm_settings.json),而 SPA 托管路由本身不过 token 闸门。
"""

from __future__ import annotations

import importlib
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import aquant.api.main as main_mod

def _resolve(root: Path, full_path: str) -> Path | None:
    """调用被测函数;实现缺失时在测试期判失败(而不是让整个模块在收集期 ImportError)。"""
    resolve = getattr(main_mod, "_resolve_static_file", None)
    assert callable(resolve), "aquant.api.main 缺少 _resolve_static_file:静态托管未做路径边界校验"
    return resolve(root, full_path)


REPO = Path(__file__).resolve().parents[2]
DIST = REPO / "frontend" / "dist"
INDEX_HTML = "<!doctype html><title>spa-index</title>"


# ---------------------------------------------------------------------------
# 纯函数:路径解析(不依赖 dist 是否存在)
# ---------------------------------------------------------------------------
class TestResolveStaticFile:
    def test_returns_file_inside_root(self, tmp_path):
        (tmp_path / "index.html").write_text("ok", encoding="utf-8")
        assert _resolve(tmp_path, "index.html") == (tmp_path / "index.html").resolve()

    def test_returns_none_for_missing_file_or_dir(self, tmp_path):
        (tmp_path / "assets").mkdir()
        assert _resolve(tmp_path, "nope.js") is None
        assert _resolve(tmp_path, "assets") is None
        assert _resolve(tmp_path, "") is None

    def test_rejects_dotdot_escape(self, tmp_path):
        secret = tmp_path.parent / "canary_secret.txt"
        secret.write_text("TOP-SECRET", encoding="utf-8")
        try:
            root = tmp_path / "dist"
            root.mkdir()
            assert _resolve(root, "../canary_secret.txt") is None
            assert _resolve(root, "assets/../../canary_secret.txt") is None
        finally:
            secret.unlink()

    def test_rejects_absolute_path(self, tmp_path):
        """Path 拼接遇到绝对路径会丢弃左侧根目录,必须显式拒绝。"""
        (tmp_path / "index.html").write_text("ok", encoding="utf-8")
        assert _resolve(tmp_path, "/etc/passwd") is None
        assert _resolve(tmp_path, "/" + str(tmp_path / "index.html")) is None

    def test_rejects_symlink_escape(self, tmp_path):
        root = tmp_path / "dist"
        root.mkdir()
        outside = tmp_path / "outside.txt"
        outside.write_text("leak", encoding="utf-8")
        (root / "link.txt").symlink_to(outside)
        assert _resolve(root, "link.txt") is None

    def test_rejects_embedded_null_byte(self, tmp_path):
        assert _resolve(tmp_path, "index.html\x00.txt") is None


# ---------------------------------------------------------------------------
# 端点级:临时造出 dist 产物并重载 api.main,让 SPA 托管路由真实生效
# ---------------------------------------------------------------------------
@pytest.fixture()
def spa_client():
    """造出 frontend/dist 后重载 aquant.api.main(模块加载时才挂载 SPA);用例后还原。"""
    if DIST.exists():
        pytest.skip("本地已存在 frontend/dist 构建产物,不覆盖真实文件")
    (DIST / "assets").mkdir(parents=True)
    (DIST / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    (DIST / "assets" / "app.js").write_text("console.log('app')", encoding="utf-8")
    canary = REPO / "frontend" / "canary_secret.txt"  # dist 之外、同在仓库目录树内
    canary.write_text("TOP-SECRET", encoding="utf-8")
    import aquant.api.main as main_mod

    main_mod = importlib.reload(main_mod)
    try:
        with TestClient(main_mod.app) as c:
            yield c
    finally:
        shutil.rmtree(DIST)
        canary.unlink(missing_ok=True)
        importlib.reload(main_mod)


class TestSpaHosting:
    def test_index_and_assets_still_served(self, spa_client):
        assert spa_client.get("/").text == INDEX_HTML
        resp = spa_client.get("/assets/app.js")
        assert resp.status_code == 200 and "console.log('app')" in resp.text
        assert spa_client.get("/index.html").text == INDEX_HTML

    def test_unknown_route_falls_back_to_index(self, spa_client):
        assert spa_client.get("/sessions/abc").text == INDEX_HTML

    @pytest.mark.parametrize(
        "path",
        [
            "/..%2Fcanary_secret.txt",                 # 相对路径上跳一级
            "/assets/..%2F..%2Fcanary_secret.txt",     # 多级上跳
            "/%2Fetc%2Fpasswd",                       # 解码后为 //etc/passwd → 绝对路径
            "/..%2F..%2F..%2F..%2F..%2F..%2Fetc%2Fpasswd",
        ],
    )
    def test_path_traversal_never_leaks_files(self, spa_client, path):
        resp = spa_client.get(path)
        assert "TOP-SECRET" not in resp.text and "root:" not in resp.text, (
            f"{path} 读到了 dist 之外的文件"
        )
        if path.startswith("/assets/"):
            # /assets 挂载点由 StaticFiles 自己拒绝越界:404 JSON,同样不泄露文件
            assert resp.status_code == 404, resp.text
        else:
            # 与其它未知路由同样回落到 SPA 首页,不暴露 dist 之外的文件是否存在
            assert resp.text == INDEX_HTML
