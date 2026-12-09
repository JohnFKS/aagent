"""全局测试夹具:测试进程与用户真实数据完全隔离。

1. HOME 重定向:经验库 / 会话 / LLM 设置 / DuckDB 缓存等模块在导入期就把
   ``Path.home() / ".aquant"`` 固化成模块常量,所以 HOME 必须在 pytest 收集
   (导入被测模块)之前就指向临时目录 —— fixture 级别的 monkeypatch 太晚。
   写在 conftest 模块顶层即可保证时机;只影响本 pytest 进程及其子进程(worker)。
   此前多条 API 用例会把经验库记录和 K 线缓存写进真实的 ~/.aquant/。
2. synthetic_bundle:会话级合成数据 bundle(零网络),供需要真实 run_backtest
   的用例复用,取代写死开发者本机路径的 bundle。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

_TEST_HOME = Path(os.environ.get("AQUANT_TEST_HOME") or tempfile.mkdtemp(prefix="aquant-test-home-"))
_TEST_HOME.mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_TEST_HOME)
os.environ["USERPROFILE"] = str(_TEST_HOME)  # Windows 下 Path.home() 读 USERPROFILE
# 3. 禁用 .env 自动加载:导入 aquant.api.main / aquant.mcp_server.server 时会读取 .env
#    (当前目录或仓库根目录)。测试进程绝不能把开发者本机的真实密钥 / token 读进来 ——
#    指向一个不存在的文件即完全关闭加载(个别用例需要时自己 monkeypatch 这个变量)。
os.environ["AQUANT_ENV_FILE"] = str(_TEST_HOME / "no-env-file-for-tests.env")
# 测试全部使用合成 bundle:显式豁免"合成数据不得回测"的硬门禁,避免真实行情网络依赖。
# 任何测试要验证拒绝行为时自行 monkeypatch.delenv 这个变量。
os.environ["AQUANT_ALLOW_SYNTHETIC_BACKTEST"] = "1"


@pytest.fixture(scope="session")
def synthetic_bundle(tmp_path_factory) -> Path:
    """合成数据 bundle(两只标的,2022~2024,约 720 个交易日);整个测试会话只构建一次。"""
    from aquant.data.bundle import build_bundle
    from aquant.data.synthetic_source import SyntheticSource

    src = SyntheticSource(n_instruments=2, start="2022-01-03", end="2024-12-31", seed=42)
    return build_bundle([src], tmp_path_factory.mktemp("synthetic-bundle"))


@pytest.fixture()
def synthetic_bundle_env(synthetic_bundle: Path, monkeypatch) -> Path:
    """把 AQUANT_BUNDLE_PATH 指到合成 bundle(default_bundle_path 每次调用读环境变量)。"""
    monkeypatch.setenv("AQUANT_BUNDLE_PATH", str(synthetic_bundle))
    return synthetic_bundle
