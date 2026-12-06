""".gitignore 回归测试:忽略规则不得误伤仓库内被跟踪的源码目录。

回归来源:根 .gitignore 曾写有未锚定的 ``experience/``(本意是运行期的经验库目录,
实际位于 ~/.aquant/experience,从不在仓库内)。该模式匹配任意深度的 experience 目录,
连源码包 ``src/aquant/agents/experience/`` 也被忽略 —— 该目录下新增的 .py 文件会被
``git add`` 静默丢弃,而「git rm -r --cached . && git add -A」这类重整索引的操作会直接
把整个包从仓库里删掉。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _check_ignore(path: Path) -> bool:
    """按仓库 .gitignore 规则判断 path 是否被忽略(文件无需真实存在)。"""
    git = shutil.which("git")
    if git is None:
        pytest.skip("git 不可用,跳过 .gitignore 规则检查")
    done = subprocess.run(
        [git, "check-ignore", "-q", "--no-index", str(path)],
        cwd=REPO, capture_output=True, check=False,
    )
    assert done.returncode in (0, 1), done.stderr.decode(errors="replace")
    return done.returncode == 0


def test_source_package_under_experience_is_not_ignored():
    """src/aquant/agents/experience/ 下的源码文件不得命中忽略规则。"""
    probe = REPO / "src" / "aquant" / "agents" / "experience" / "new_module_probe.py"
    assert not _check_ignore(probe), (
        "源码包 src/aquant/agents/experience/ 被 .gitignore 误忽略:"
        "新增文件会被 git add 静默丢弃,请把 experience/ 这类目录规则锚定为 /experience/"
    )


def test_runtime_data_dir_is_still_ignored():
    """仓库根目录下的本地运行数据(.aquant/、.env、.venv)仍保持忽略。"""
    for rel in (".aquant/sessions/s_1.json", ".env", ".venv/bin/python", "experience/case.json"):
        assert _check_ignore(REPO / rel), f"{rel} 应被忽略"
