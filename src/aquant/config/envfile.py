"""可选的 ``.env`` 加载(零依赖):把文件里的 ``AQUANT_*`` 变量补进 ``os.environ``。

约定:
- 只补不覆盖:已经在进程环境里存在的变量一律以环境为准(shell export / 容器注入 /
  CI secrets 的优先级高于文件);
- 只接受 ``AQUANT_`` 前缀的键,外加显式白名单 ``TUSHARE_TOKEN`` / ``FRED_API_KEY``
  (这两个是第三方数据源凭据,网页设置也可保存),其它键一律忽略,避免污染子进程环境;
- 语法是 dotenv 的常用子集:``export`` 前缀、``#`` 注释、单/双引号、行内注释、
  值首部的 ``~`` 展开到用户目录;不做变量插值;
- 查找顺序:``AQUANT_ENV_FILE`` 指定的文件 → 当前工作目录的 ``.env`` → 源码仓库根目录
  的 ``.env``(从源码运行时)。文件不存在时什么都不做。

加载时机:REST 服务(uvicorn)与 MCP server 进程入口各调用一次 ``load_env_file()``;
平台内所有读取环境变量的地方都是调用时才读,启动时加载一次即可全程生效。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

ENV_FILE_VAR = "AQUANT_ENV_FILE"
KEY_PREFIX = "AQUANT_"
# 第三方数据源凭据:无 AQUANT_ 前缀但确实需要支持从 .env 读取
EXTRA_KEYS = frozenset({"TUSHARE_TOKEN", "FRED_API_KEY"})
_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def parse_env_text(text: str) -> dict[str, str]:
    """解析 .env 文本 → {KEY: VALUE}(全部键,不过滤前缀;语法错误行抛 ValueError)。"""
    out: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not _KEY_RE.match(key):
            raise ValueError(f".env 第 {lineno} 行无法解析(应为 KEY=VALUE):{raw.strip()!r}")
        value = value.strip()
        if value[:1] in ("'", '"'):
            quote = value[0]
            end = value.find(quote, 1)
            if end == -1:
                raise ValueError(f".env 第 {lineno} 行引号未闭合:{raw.strip()!r}")
            parsed = value[1:end]
        else:
            # 不带引号:空白后的 # 视为行内注释
            parsed = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        if parsed.startswith("~"):
            parsed = os.path.expanduser(parsed)
        out[key] = parsed
    return out


def _candidate_paths(explicit: str | Path | None) -> list[Path]:
    if explicit is not None:
        return [Path(explicit).expanduser()]
    paths = [Path.cwd() / ".env"]
    repo_root = Path(__file__).resolve().parents[3]
    if (repo_root / "pyproject.toml").exists():
        paths.append(repo_root / ".env")  # 从源码仓库运行(MCP 客户端的工作目录不定)
    unique: list[Path] = []
    for candidate in paths:
        if candidate not in unique:
            unique.append(candidate)
    return unique


def load_env_file(path: str | Path | None = None) -> dict[str, str]:
    """把 .env 里的 ``AQUANT_*`` 与白名单凭据补进 os.environ,返回实际写入的变量。

    :param path: 显式文件路径;缺省取环境变量 ``AQUANT_ENV_FILE``,仍未设置则依次查找
        当前目录与仓库根目录的 ``.env``。找不到文件返回 {}。
    :raises ValueError: 文件存在但语法无法解析(配置错误应尽早暴露,而不是静默忽略)。
    """
    explicit = path if path is not None else os.environ.get(ENV_FILE_VAR)
    loaded: dict[str, str] = {}
    for candidate in _candidate_paths(explicit):
        if not candidate.is_file():
            continue
        parsed = parse_env_text(candidate.read_text(encoding="utf-8"))
        for key, value in parsed.items():
            if ((key.startswith(KEY_PREFIX) or key in EXTRA_KEYS)
                    and key != ENV_FILE_VAR and key not in os.environ):
                os.environ[key] = value
                loaded[key] = value
        break  # 只加载找到的第一个文件,不做多文件合并
    return loaded
