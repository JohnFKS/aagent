"""可选 .env 加载器测试(aquant.config.envfile):语法、只补不覆盖、前缀过滤、入口接线,
以及与仓库 .env.example 的一致性(文档里出现的变量必须是代码真正读取的,反之亦然)。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from aquant.config import envfile

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture()
def clean_env(monkeypatch, tmp_path):
    """清掉全部 AQUANT_* 变量(含 conftest 设置的禁用开关),env 文件指向临时目录。

    加载器直接写 os.environ(不经 monkeypatch),用例结束必须把这些新写入的变量清掉,
    否则会泄漏到后续用例(例如把 /from/file 当成 bundle 路径)。
    """
    for name in [k for k in os.environ if k.startswith("AQUANT_")]:
        monkeypatch.delenv(name, raising=False)
    yield tmp_path
    for name in [k for k in os.environ if k.startswith("AQUANT_")]:
        os.environ.pop(name, None)
    # 被删除的原有变量由 monkeypatch 在其后恢复


class TestParse:
    def test_syntax_subset(self, monkeypatch):
        monkeypatch.setenv("HOME", "/home/tester")
        text = """
            # 注释行与空行
            export AQUANT_MCP_MODE=proxy
            AQUANT_LLM_MODEL="qwen plus # 不是注释"
            AQUANT_LLM_API_KEY='sk-#1'
            AQUANT_LLM_TIMEOUT=300   # 行内注释
            AQUANT_BUNDLE_PATH=~/data/bundle
            AQUANT_LLM_BASE_URL=

            OTHER_TOOL_KEY=ignored-by-prefix
        """
        parsed = envfile.parse_env_text(text)
        assert parsed == {
            "AQUANT_MCP_MODE": "proxy",
            "AQUANT_LLM_MODEL": "qwen plus # 不是注释",
            "AQUANT_LLM_API_KEY": "sk-#1",
            "AQUANT_LLM_TIMEOUT": "300",
            "AQUANT_BUNDLE_PATH": "/home/tester/data/bundle",
            "AQUANT_LLM_BASE_URL": "",
            "OTHER_TOOL_KEY": "ignored-by-prefix",
        }

    @pytest.mark.parametrize(
        "line, message",
        [("AQUANT_NO_EQUALS_SIGN", "无法解析"), ("1BAD=x", "无法解析"), ('AQUANT_X="未闭合', "引号未闭合")],
    )
    def test_syntax_errors_name_the_line(self, line, message):
        with pytest.raises(ValueError, match=message) as excinfo:
            envfile.parse_env_text("AQUANT_OK=1\n" + line + "\n")
        assert "第 2 行" in str(excinfo.value)


class TestLoad:
    def test_loads_only_aquant_prefix_and_never_overrides(self, clean_env, monkeypatch):
        env_file = clean_env / "custom.env"
        env_file.write_text(
            "AQUANT_BUNDLE_PATH=/from/file\nAQUANT_MCP_TOKEN=tkn-file\nAQUANT_MCP_MODE=proxy\nOTHER_KEY=x\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("AQUANT_MCP_TOKEN", "tkn-shell")  # 环境里已有:以环境为准
        monkeypatch.setenv("AQUANT_ENV_FILE", str(env_file))
        loaded = envfile.load_env_file()
        assert loaded == {"AQUANT_BUNDLE_PATH": "/from/file", "AQUANT_MCP_MODE": "proxy"}
        assert os.environ["AQUANT_MCP_TOKEN"] == "tkn-shell"
        assert "OTHER_KEY" not in os.environ
        assert envfile.load_env_file() == {}  # 已加载过:环境中已存在,不再写入

    def test_explicit_argument_beats_env_var(self, clean_env, monkeypatch):
        (clean_env / "a.env").write_text("AQUANT_BUNDLE_PATH=/a\n", encoding="utf-8")
        (clean_env / "b.env").write_text("AQUANT_BUNDLE_PATH=/b\n", encoding="utf-8")
        monkeypatch.setenv("AQUANT_ENV_FILE", str(clean_env / "b.env"))
        assert envfile.load_env_file(clean_env / "a.env") == {"AQUANT_BUNDLE_PATH": "/a"}
        assert os.environ["AQUANT_BUNDLE_PATH"] == "/a"

    def test_missing_file_is_a_no_op(self, clean_env, monkeypatch):
        monkeypatch.setenv("AQUANT_ENV_FILE", str(clean_env / "does-not-exist.env"))
        assert envfile.load_env_file() == {}
        monkeypatch.delenv("AQUANT_ENV_FILE")
        monkeypatch.chdir(clean_env)  # 当前目录没有 .env
        assert envfile.load_env_file() == {}

    def test_dotenv_in_working_directory(self, clean_env, monkeypatch):
        monkeypatch.delenv("AQUANT_ENV_FILE", raising=False)
        monkeypatch.chdir(clean_env)
        (clean_env / ".env").write_text("AQUANT_API_BASE=http://127.0.0.1:9000\n", encoding="utf-8")
        assert envfile.load_env_file() == {"AQUANT_API_BASE": "http://127.0.0.1:9000"}
        assert os.environ["AQUANT_API_BASE"] == "http://127.0.0.1:9000"

    def test_malformed_file_raises_instead_of_silent_skip(self, clean_env, monkeypatch):
        env_file = clean_env / "broken.env"
        env_file.write_text("AQUANT_MCP_MODE proxy\n", encoding="utf-8")
        with pytest.raises(ValueError, match="无法解析"):
            envfile.load_env_file(env_file)

    def test_disabled_for_the_test_process(self):
        """根 conftest 把加载指向一个不存在的文件:仓库里即使有 .env,测试也不会读到真实密钥。"""
        assert os.environ["AQUANT_ENV_FILE"]
        assert not Path(os.environ["AQUANT_ENV_FILE"]).exists()


class TestEntryPoints:
    def test_api_and_mcp_modules_load_env_on_import(self, tmp_path):
        """REST 服务与 MCP server 进程启动即加载 .env;入口模块的其它行为不受影响。"""
        env_file = tmp_path / "custom.env"
        env_file.write_text("AQUANT_BUNDLE_PATH=/from/env/file\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("AQUANT_")}
        env["AQUANT_ENV_FILE"] = str(env_file)
        code = (
            "import aquant.api.main, aquant.mcp_server.server, aquant.config.schema as s;"
            "print(s.default_bundle_path())"
        )
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=180)
        assert out.returncode == 0, out.stderr[-2000:]
        assert out.stdout.strip().endswith("/from/env/file")

    @pytest.mark.parametrize(
        "module",
        ["aquant.verify.accuracy_cli", "aquant.data.build_bundle", "aquant.data.benchmark", "aquant.cli"],
    )
    def test_cli_entry_points_load_env(self, tmp_path, module):
        """各 CLI 的 main() 开头加载 .env(click 的 --help 不会执行组回调,改用真实子命令 validate)。"""
        env_file = tmp_path / "custom.env"
        env_file.write_text("AQUANT_BUNDLE_PATH=/from/cli-env\n", encoding="utf-8")
        strategy = tmp_path / "strategy.py"
        strategy.write_text("def init(context):\n    pass\n\ndef handle_bar(context, bar_dict):\n    pass\n", encoding="utf-8")
        argv = ["validate", str(strategy)] if module == "aquant.cli" else ["--help"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("AQUANT_")}
        env["AQUANT_ENV_FILE"] = str(env_file)
        # --help 会让 argparse 以 SystemExit 退出:接住它,打印环境后再按原退出码结束
        code = (
            "import sys, os\n"
            f"import {module} as m\n"
            "try:\n"
            "    rc = m.main(sys.argv[1:])\n"
            "except SystemExit as exc:\n"
            "    rc = exc.code\n"
            "print('ENVFILE:' + os.environ.get('AQUANT_BUNDLE_PATH', ''), file=sys.stderr)\n"
            "sys.exit(rc or 0)\n"
        )
        out = subprocess.run([sys.executable, "-c", code, *argv], env=env, capture_output=True, text=True, timeout=180)
        assert out.returncode == 0, out.stderr[-2000:]
        assert "ENVFILE:/from/cli-env" in out.stderr


class TestEnvExample:
    SRC = REPO / "src" / "aquant"

    def _python_sources(self) -> str:
        return "\n".join(p.read_text(encoding="utf-8") for p in sorted(self.SRC.rglob("*.py")))

    def _example_keys(self) -> set[str]:
        """样例文件里提到的全部变量名(含注释掉的行 —— 注释也是文档)。"""
        text = (REPO / ".env.example").read_text(encoding="utf-8")
        return set(re.findall(r"AQUANT_[A-Z0-9_]+", text))

    def test_example_parses(self):
        assert "AQUANT_LLM_BASE_URL" in self._example_keys()

    def test_every_documented_variable_is_read_by_the_code(self):
        """防止文档漂移:.env.example 里的每个变量都必须在源码里以字符串字面量出现。
        (AQUANT_LLM_TIMEOUT 曾只写在 README 里而代码并不读取。)"""
        src = self._python_sources()
        known = set(re.findall(r"\"(AQUANT_[A-Z0-9_]+)\"", src))
        assert sorted(self._example_keys() - known) == []

    def test_every_variable_the_code_reads_is_documented(self):
        """反向约束:源码里通过 os.environ / getenv 或常量定义读取的 AQUANT_* 变量都必须有文档。"""
        src = self._python_sources()
        read = set(re.findall(r"(?:environ\.get|getenv|environ\[)\(\s*\"(AQUANT_[A-Z0-9_]+)\"", src))
        read |= set(re.findall(r"^[A-Z_]+\s*=\s*\"(AQUANT_[A-Z0-9_]+)\"", src, flags=re.M))
        assert read, "扫描正则失效"
        assert sorted(read - self._example_keys()) == []
