#!/bin/bash
# Start the Mole Web Panel in the background.
# Usage: ./start-panel.sh            默认端口 8791
#        MOLE_PANEL_PORT=8792 ./start-panel.sh   自定义端口
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PANEL="$SELF_DIR/Mole-Package/panel/mole_panel.py"
PORT="${MOLE_PANEL_PORT:-8791}"

if [[ ! -f "$PANEL" ]]; then
    printf '错误：找不到 %s\n' "$PANEL" >&2
    exit 1
fi

if command -v lsof > /dev/null 2>&1 && lsof -nP -iTCP:"$PORT" -sTCP:LISTEN > /dev/null 2>&1; then
    printf '端口 %s 已被占用，面板可能已在运行：http://127.0.0.1:%s\n' "$PORT" "$PORT" >&2
    printf '如需换端口：MOLE_PANEL_PORT=8792 ./start-panel.sh\n' >&2
    exit 1
fi

nohup python3 "$PANEL" --no-open --port "$PORT" > /dev/null 2>&1 &
PANEL_PID=$!

for _ in $(seq 1 24); do
    sleep 0.5
    if curl -sf --max-time 2 "http://127.0.0.1:$PORT/api/ping" > /dev/null 2>&1; then
        printf 'Mole 面板已启动：http://127.0.0.1:%s （PID %s）\n' "$PORT" "$PANEL_PID"
        printf '停止：kill %s\n' "$PANEL_PID"
        exit 0
    fi
    if ! kill -0 "$PANEL_PID" 2> /dev/null; then
        printf '面板启动失败：Python 进程已退出。手动排查：\n    python3 "%s" --no-open --port %s\n' "$PANEL" "$PORT" >&2
        exit 1
    fi
done

printf '面板启动超时，请手动排查：\n    python3 "%s" --no-open --port %s\n' "$PANEL" "$PORT" >&2
exit 1
