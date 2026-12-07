#!/usr/bin/env bash
# 启动完整平台:前端(API 托管 dist)+ 后端 API + 数据 bundle
# 用法: scripts/start_platform.sh [--lan] [port] [bundle_path]
#   --lan 等价于 AQUANT_HOST=0.0.0.0;绑定非本机地址时**必须**先配置
#   AQUANT_MCP_TOKEN 或 AQUANT_MCP_TOKENS(可写在 .env),否则拒绝启动。
#
# bundle 解析顺序:第 2 个参数 > AQUANT_BUNDLE_PATH > ~/.aquant/bundle-baostock。
# 默认 bundle 不存在时不直接退出,而是自动构建一份合成数据的演示 bundle
# (零网络,落在 ~/.aquant/bundle-synth)并把页面先跑起来;需要真实行情
# 请按 README「真实数据构建」手动构建。显式传了路径或设置了 AQUANT_BUNDLE_PATH
# 却不存在时仍然报错退出;AQUANT_AUTO_DEMO=0 可关闭自动构建。
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/_python.sh

# 先加载 .env(令牌/LLM 凭据/bundle 路径);密钥不入源码与日志
if [ -f .env ]; then
    set -a
    # shellcheck disable=SC1091
    source .env
    set +a
fi

HOST="${AQUANT_HOST:-127.0.0.1}"
if [ "${1:-}" = "--lan" ]; then
    HOST="0.0.0.0"
    shift
fi
PORT="${1:-8000}"
BUNDLE_EXPLICIT=0
if [ -n "${2:-}" ] || [ -n "${AQUANT_BUNDLE_PATH:-}" ]; then
    BUNDLE_EXPLICIT=1
fi
# 默认 bundle:Baostock 主力 + AKShare 跨源校验构建的数据
BUNDLE="${2:-${AQUANT_BUNDLE_PATH:-$HOME/.aquant/bundle-baostock}}"

# 绑定地址安全检查(先于数据构建):非 loopback 必须有 token
if ! "$PY" -m aquant.config.network_cli "$HOST" "$PORT"; then
    exit 1
fi

if [ ! -f "$BUNDLE/instruments.pk" ]; then
    if [ "$BUNDLE_EXPLICIT" = "1" ]; then
        echo "bundle 不存在: $BUNDLE" >&2
        echo "构建默认 Baostock bundle(含 AKShare 跨源比价):" >&2
        echo "  \"$PY\" -m aquant.data.build_bundle --source baostock --codes 000001,600519 --out \"$BUNDLE\" --start 2021-01-01 --end 2026-11-15" >&2
        echo "或构建零网络的合成数据 bundle:" >&2
        echo "  \"$PY\" -m aquant.data.build_bundle --source synthetic --out \"$BUNDLE\"" >&2
        exit 1
    fi
    if [ "${AQUANT_AUTO_DEMO:-1}" = "0" ]; then
        echo "bundle 不存在: $BUNDLE(已设置 AQUANT_AUTO_DEMO=0,不自动构建演示数据)" >&2
        exit 1
    fi
    BUNDLE="$HOME/.aquant/bundle-synth"
    if [ ! -f "$BUNDLE/instruments.pk" ]; then
        echo "默认 bundle 不存在,自动构建合成数据的演示 bundle → $BUNDLE(零网络,约 1 分钟,视机器而定)"
        "$PY" -m aquant.data.build_bundle --source synthetic --out "$BUNDLE" \
            --n 3 --start 2023-01-01 --end 2024-12-31
    fi
    echo "提示:当前使用合成演示数据(随机行情),回测结果没有投资意义;真实行情请按 README 构建。"
fi

if [ ! -f frontend/dist/index.html ]; then
    echo "前端未构建,先执行: cd frontend && pnpm install && pnpm build"
    exit 1
fi

export AQUANT_BUNDLE_PATH="$BUNDLE"
echo "启动 AQ-Platform (bundle: $BUNDLE, LLM: ${AQUANT_LLM_MODEL:-deterministic-fallback})"
exec "$PY" -m uvicorn aquant.api.main:app --host "$HOST" --port "$PORT"
