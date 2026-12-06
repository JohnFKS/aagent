#!/usr/bin/env bash
# 各脚本共用:解析"能 import aquant 的 Python 解释器"。
#   优先级:AQUANT_PYTHON 环境变量 > 项目内 .venv > 当前环境 PATH 上的 python3
#   (venv 与 conda 环境激活后都落在 PATH 上,不再强制要求存在 .venv)。
# 用法:source "$(dirname "${BASH_SOURCE[0]}")/_python.sh"   之后使用 "$PY"
if [ -n "${AQUANT_PYTHON:-}" ]; then
    PY="$AQUANT_PYTHON"
elif [ -x "$(dirname "${BASH_SOURCE[0]}")/../.venv/bin/python" ]; then
    PY="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.venv/bin" && pwd)/python"
else
    PY="$(command -v python3 || command -v python)"
fi

if [ -z "${PY:-}" ] || ! "$PY" -c 'import aquant' >/dev/null 2>&1; then
    echo "找不到能 import aquant 的 Python 解释器(当前:${PY:-未找到})。" >&2
    echo "请先激活安装了本项目的环境(venv:source .venv/bin/activate;conda:conda activate <环境名>)," >&2
    echo "或用 AQUANT_PYTHON=/path/to/python 指定,并确认已执行 pip install -e \".[dev,mcp]\"。" >&2
    exit 1
fi
