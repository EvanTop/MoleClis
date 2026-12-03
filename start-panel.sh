#!/bin/bash
# Start the MoleClis Web Panel in the background, detached from this terminal.
# Usage: ./start-panel.sh                          使用已保存的端口（默认 8791）
#        MOLE_PANEL_PORT=8792 ./start-panel.sh     临时指定端口
# 端口可在面板「其他工具 → 面板端口」中随时修改；若端口被占用，面板会弹窗让你选新端口。
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PANEL="$SELF_DIR/Mole-Package/panel/mole_panel.py"
PY="${MOLE_PANEL_PYTHON:-/usr/bin/python3}"
STATE_DIR="$HOME/Library/Application Support/MolePanel"
SESSION="$STATE_DIR/session.json"
LOG="$STATE_DIR/panel.log"

if [[ ! -f "$PANEL" ]]; then
    printf '错误：找不到 %s\n' "$PANEL" >&2
    exit 1
fi
if [[ ! -x "$PY" ]]; then
    PY="$(command -v python3 || true)"
fi
if [[ -z "$PY" ]]; then
    printf '错误：找不到 python3，请先安装 Xcode 命令行工具（xcode-select --install）。\n' >&2
    exit 1
fi

mkdir -p "$STATE_DIR"

running_port() {
    [[ -f "$SESSION" ]] || return 1
    local p
    p="$("$PY" -c 'import json,sys;print(json.load(open(sys.argv[1])).get("port",""))' "$SESSION" 2> /dev/null || true)"
    [[ -n "$p" ]] || return 1
    if curl -sf --max-time 2 "http://127.0.0.1:$p/api/ping" > /dev/null 2>&1; then
        printf '%s\n' "$p"
        return 0
    fi
    return 1
}

# 1. 已有实例在跑：直接唤醒，不重复启动
if P="$(running_port)"; then
    printf 'MoleClis 面板已在运行：http://127.0.0.1:%s\n' "$P"
    open "http://127.0.0.1:$P" 2> /dev/null || true
    exit 0
fi

# 2. 启动面板：start_new_session=True 让进程脱离终端会话，关闭终端也不会被回收
spawn() {
    "$PY" -c 'import os, subprocess, sys
py, panel, log, extra = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
out = open(log, "a")
subprocess.Popen([py, panel] + extra, cwd=os.path.dirname(panel),
                 stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                 start_new_session=True)' "$PY" "$PANEL" "$LOG" "$@"
}

if [[ -n "${MOLE_PANEL_PORT:-}" ]]; then
    spawn --port "$MOLE_PANEL_PORT"
else
    spawn
fi

# 3. 探活：端口以面板写入的 session.json 为准（占用时会自动顺延或弹窗询问）
for _ in $(seq 1 40); do
    sleep 0.5
    if P="$(running_port)"; then
        printf 'MoleClis 面板已启动：http://127.0.0.1:%s\n' "$P"
        printf '首次打开该地址会自动安装 Mac 应用到「应用程序」（MoleClis.app）。\n'
        printf '日志：%s\n' "$LOG"
        exit 0
    fi
done

printf '面板启动超时，请查看日志排查：%s\n' "$LOG" >&2
exit 1
