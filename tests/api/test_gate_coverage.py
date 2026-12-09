"""token 闸门覆盖性测试:保证「闸门开启后 /api 全部 fail-closed」是事实而不只是约定。

背景(回归来源):闸门靠各端点自行声明 ``Depends(require_mcp_token(scope=...))`` 并把路径
登记进 ``SCOPE_ROUTES``。两件事都靠人记,后加的端点一旦漏掉就会出两种事故:
- 漏声明依赖 + 漏登记路径 → 端点完全不过闸门(曾发生于 /api/data/*:含删除标的、清空缓存);
- 声明了依赖但漏登记路径 → 闸门一开该端点对任何 token 都 403
  (曾发生于 /api/progress/{pid} 与 /api/settings/llm)。

因此这里做两类测试:
1. 元测试:遍历 app.routes 下全部 /api 路由,逐条核对「依赖已声明」且「声明档位的规则表
   确实放行该路径」——以后新增端点忘了任何一步,本测试直接红;
2. 行为测试:对历史上出过事故的三族端点做真实的 401/403/放行断言。
"""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from aquant.agents.llm import DeterministicLLM
from aquant.api import token_gate
from aquant.api.main import app
from stubs import GOOD_CODE

START, END = "2024-01-02", "2024-06-28"

READONLY_TOKEN = "tkn_ro_cov"
READWRITE_TOKEN = "tkn_rw_cov"
TOKENS_JSON = json.dumps(
    {
        READONLY_TOKEN: {"scope": "readonly", "name": "只读访客"},
        READWRITE_TOKEN: {"scope": "readwrite", "name": "mcp默认"},
    },
    ensure_ascii=False,
)

# 明确不设闸门的 /api 端点(健康检查需要被探活方无凭据访问;不得回传任何敏感信息)
GATE_EXEMPT = {"/api/health"}
_GATE_NAME_PREFIX = "require_mcp_token[scope="


@pytest.fixture()
def client():
    """注入确定性 LLM + 清空限流窗口;LLM 设置文件指向临时目录,不碰 ~/.aquant。"""
    app.state.llm = DeterministicLLM()
    token_gate._reset_rate_limits()
    with TestClient(app) as c:
        yield c
    app.state.llm = None
    token_gate._reset_rate_limits()


@pytest.fixture(autouse=True)
def _clean_gate_state(monkeypatch, tmp_path):
    monkeypatch.delenv("AQUANT_MCP_TOKENS", raising=False)
    monkeypatch.delenv("AQUANT_MCP_TOKEN", raising=False)
    monkeypatch.setenv("AQUANT_LLM_SETTINGS_PATH", str(tmp_path / "llm_settings.json"))
    token_gate._reset_rate_limits()
    yield
    token_gate._reset_rate_limits()


def _gate(monkeypatch) -> None:
    monkeypatch.setenv("AQUANT_MCP_TOKENS", TOKENS_JSON)


def _stub_data_admin(monkeypatch) -> None:
    """数据管理端点的业务依赖全部打桩:只验证闸门,不依赖真实 bundle。"""
    from aquant.api import data_admin

    monkeypatch.setattr(data_admin, "_bundle_inventory", lambda: {"bundle_path": "/stub/bundle"})
    monkeypatch.setattr(data_admin, "bundle_calendar", lambda bundle: ("2024-01-02", "2024-06-28"))
    monkeypatch.setattr(data_admin, "remove_instruments", lambda bundle, oids: {"removed": sorted(oids)})
    monkeypatch.setattr(
        data_admin, "ensure_coverage",
        lambda bundle, start, end, extra_oids=None, **kwargs: {"added": [], "evicted": []},
    )
    monkeypatch.setattr(
        data_admin, "load_instruments",
        lambda bundle: {"600519.XSHG": {"type": "CS", "symbol": "测试"}},
    )


# ---------------------------------------------------------------------------
# 1. 元测试:路由表 × 依赖声明 × SCOPE_ROUTES 三方一致
# ---------------------------------------------------------------------------
_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def _walk_api_routes(routes):
    """递归枚举全部 APIRoute,不依赖 FastAPI 的路由组织方式。

    子路由器在旧版 FastAPI 会被摊平进 app.routes;新版(实测 0.165)则以
    _IncludedRouter 容器挂载,真正的路由在 original_router.routes 里 ——
    只遍历 app.routes 顶层会漏掉 include_router 进来的整组端点。
    """
    from fastapi.routing import APIRoute

    for route in routes:
        if isinstance(route, APIRoute):
            yield route
            continue
        inner = getattr(route, "routes", None)
        if inner is None:
            inner = getattr(getattr(route, "original_router", None), "routes", None)
        if inner:
            yield from _walk_api_routes(inner)


def _api_operations() -> set[tuple[str, str]]:
    """app 实际提供的全部 /api 操作集合:{(方法, 路径模板)}。"""
    return {
        (method, route.path)
        for route in _walk_api_routes(app.routes)
        if route.path.startswith("/api/")
        for method in (route.methods or set()) & _HTTP_METHODS
    }


def _gate_scopes(route) -> list[str]:
    """递归收集路由依赖图里声明的全部闸门 scope(含 router 级 dependencies)。"""
    found: list[str] = []

    def walk(dependant) -> None:
        for sub in dependant.dependencies:
            name = getattr(sub.call, "__name__", "")
            if name.startswith(_GATE_NAME_PREFIX):
                found.append(name[len(_GATE_NAME_PREFIX):-1])
            walk(sub)

    walk(route.dependant)
    return found


def _concrete_path(route_path: str) -> str:
    """把 /api/backtests/{jid} 这类路径参数替换成占位段,得到可拿去匹配规则表的路径。"""
    return re.sub(r"\{[^}]+\}", "x", route_path)


def test_route_enumeration_covers_openapi_schema():
    """守卫测试的自检:上面这套枚举必须看到 app 对外提供的每一个 /api 操作。

    与 OpenAPI schema 交叉比对 —— FastAPI 再改路由组织方式导致枚举漏项时,
    这里先红,而不是让下面两条断言静默失去覆盖(曾因只遍历 app.routes 顶层而
    漏掉 include_router 进来的 /api/data/*)。
    """
    schema_ops = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/api/")
        for method in operations
        if method.upper() in _HTTP_METHODS
    }
    assert _api_operations() == schema_ops


def test_every_api_route_declares_the_gate():
    """/api 下除显式豁免的端点外,每个操作都必须挂 require_mcp_token 依赖。"""
    missing = [
        f"{method} {route.path}"
        for route in _walk_api_routes(app.routes)
        if route.path.startswith("/api/") and route.path not in GATE_EXEMPT
        for method in (route.methods or set()) & _HTTP_METHODS
        if not _gate_scopes(route)
    ]
    assert not missing, f"以下 /api 端点未挂 token 闸门(闸门开启后等于未鉴权):{missing}"


def test_exempt_routes_are_exactly_health():
    """豁免清单保持最小:只允许健康检查不带闸门(它必须能被无凭据探活)。"""
    exempt_declared = {route.path for route in _walk_api_routes(app.routes) if route.path in GATE_EXEMPT}
    assert exempt_declared == GATE_EXEMPT


def test_every_declared_scope_actually_admits_the_route():
    """端点声明了 scope=X,则 SCOPE_ROUTES[X] 必须放行其具体路径,否则闸门开启后恒 403。"""
    mismatched = []
    for route in _walk_api_routes(app.routes):
        if not route.path.startswith("/api/"):
            continue
        concrete = _concrete_path(route.path)
        for scope in _gate_scopes(route):
            if not token_gate._path_allowed(scope, concrete):
                mismatched.append(f"{route.path}(scope={scope})")
    assert not mismatched, (
        f"以下端点声明了闸门 scope,但 SCOPE_ROUTES 未登记对应路径(闸门开启后会被 403):{mismatched}"
    )


def test_readwrite_rules_superset_readonly_rules():
    """闸门按「档位序数 ≥ 端点要求 且 路径在 token 自身档位的规则表内」双重检查,
    所以 readwrite 的规则表必须覆盖 readonly 的全部路径,否则高权限 token 反被拒。"""
    readonly_rules = set(token_gate.SCOPE_ROUTES["readonly"])
    assert readonly_rules <= set(token_gate.SCOPE_ROUTES["readwrite"])


# ---------------------------------------------------------------------------
# 2. 行为测试:历史上出过事故的三族端点
# ---------------------------------------------------------------------------
class TestDataEndpointsAreGated:
    """/api/data/*(含删除标的、清空缓存、触发联网重建):必须过闸门,全部 readwrite。"""

    def test_missing_token_gets_401(self, client, monkeypatch):
        _gate(monkeypatch)
        assert client.get("/api/data/overview").status_code == 401
        assert client.post("/api/data/cache/clear").status_code == 401
        assert client.post(
            "/api/data/fetch", json={"oids": ["600519.XSHG"]}
        ).status_code == 401
        assert client.post(
            "/api/data/instruments/remove", json={"oids": ["600519.XSHG"]}
        ).status_code == 401

    def test_readonly_token_gets_403(self, client, monkeypatch):
        _gate(monkeypatch)
        headers = {"X-MCP-Token": READONLY_TOKEN}
        for method, path, payload in (
            ("GET", "/api/data/overview", None),
            ("POST", "/api/data/fetch", {"oids": ["600519.XSHG"]}),
            ("POST", "/api/data/instruments/remove", {"oids": ["600519.XSHG"]}),
            ("POST", "/api/data/cache/clear", None),
        ):
            resp = client.request(method, path, json=payload, headers=headers)
            assert resp.status_code == 403, f"{method} {path}"

    def test_readwrite_token_passes(self, client, monkeypatch):
        _gate(monkeypatch)
        _stub_data_admin(monkeypatch)
        headers = {"X-MCP-Token": READWRITE_TOKEN}
        resp = client.get("/api/data/overview", headers=headers)
        assert resp.status_code == 200 and resp.json()["bundle_path"] == "/stub/bundle"
        resp = client.post("/api/data/cache/clear", headers=headers)
        assert resp.status_code == 200 and resp.json()["ok"] is True
        resp = client.post(
            "/api/data/instruments/remove", json={"oids": ["600519.XSHG"]}, headers=headers
        )
        assert resp.status_code == 200 and resp.json()["removed"] == ["600519.XSHG"]
        resp = client.post("/api/data/fetch", json={"oids": ["600519.XSHG"]}, headers=headers)
        assert resp.status_code == 200 and resp.json()["ok"] is True


class TestSettingsEndpointsAdmitted:
    """LLM 设置端点:GET 声明 readonly、写操作 readwrite,规则表必须登记(曾恒 403)。"""

    PAYLOAD = {
        "provider": "custom", "base_url": "https://api.example.com/v1",
        "api_key": "sk-test-1234567890", "model": "test-model",
    }

    def test_readonly_token_can_read_but_not_write(self, client, monkeypatch):
        _gate(monkeypatch)
        headers = {"X-MCP-Token": READONLY_TOKEN}
        resp = client.get("/api/settings/llm", headers=headers)
        assert resp.status_code == 200 and resp.json()["configured"] is False
        assert client.put("/api/settings/llm", json=self.PAYLOAD, headers=headers).status_code == 403
        assert client.delete("/api/settings/llm", headers=headers).status_code == 403
        assert client.post(
            "/api/settings/llm/test", json=self.PAYLOAD, headers=headers
        ).status_code == 403

    def test_readwrite_token_full_access(self, client, monkeypatch):
        _gate(monkeypatch)
        headers = {"X-MCP-Token": READWRITE_TOKEN}
        resp = client.put("/api/settings/llm", json=self.PAYLOAD, headers=headers)
        assert resp.status_code == 200 and resp.json()["has_api_key"] is True
        assert "api_key" not in resp.json()  # 明文密钥永不回传
        resp = client.get("/api/settings/llm", headers=headers)
        assert resp.status_code == 200 and resp.json()["model"] == "test-model"
        # 连接测试会把请求发往真实 base_url,这里只验证闸门放行后进入业务逻辑
        # (未联网时以 400 的 ok=false 返回,而不是被闸门拦成 403)。
        resp = client.delete("/api/settings/llm", headers=headers)
        assert resp.status_code == 200 and resp.json()["configured"] is False

    def test_missing_token_gets_401(self, client, monkeypatch):
        _gate(monkeypatch)
        assert client.get("/api/settings/llm").status_code == 401


class TestProgressEndpointAdmitted:
    """实时进度端点带路径参数(/api/progress/{pid}):规则表必须按前缀放行(曾恒 403)。"""

    def test_readonly_token_reaches_progress_lookup(self, client, monkeypatch):
        """闸门放行后进入业务逻辑:未追踪的 id 由端点自身返回 404,而不是被拦成 403。"""
        _gate(monkeypatch)
        resp = client.get("/api/progress/bt_not_tracked", headers={"X-MCP-Token": READONLY_TOKEN})
        assert resp.status_code == 404, resp.text

    def test_readonly_token_reads_live_progress(self, client, monkeypatch):
        """真实链路:提交后台回测(写 token)后,只读 token 能轮询到进度快照。"""
        _gate(monkeypatch)

        def fake_run_backtest(*args, progress_id=None, **kwargs):
            # 打桩回测:按真实 run_backtest 的约定登记一次进度,供 /api/progress 查询
            from aquant.runner.progress import get_registry

            state = get_registry().start(progress_id)
            state.add("stage", "打桩回测", data={"stage": "running", "label": "回测中", "percent": 50})
            get_registry().finish(progress_id, "completed")
            return {"summary": {"sharpe": 1.0}, "trades": [], "verdict": None}

        monkeypatch.setattr("aquant.runner.backtest.run_backtest", fake_run_backtest)
        app.state.backtest_jobs = None
        try:
            resp = client.post(
                "/api/backtests", json={"code": GOOD_CODE, "start": START, "end": END},
                headers={"X-MCP-Token": READWRITE_TOKEN},
            )
            assert resp.status_code == 200, resp.text
            job = resp.json()
            app.state.backtest_jobs.get(job["job_id"]).thread.join(timeout=10)
            resp = client.get(
                f"/api/progress/{job['progress_id']}", headers={"X-MCP-Token": READONLY_TOKEN}
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "completed"
            assert any(e["type"] == "stage" for e in resp.json()["events"])
        finally:
            app.state.backtest_jobs = None
