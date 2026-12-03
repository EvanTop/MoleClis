#!/bin/bash
# Mole for Mac — self-contained installer
# Usage: chmod +x install.sh && ./install.sh
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MOLE_PKG="$SELF_DIR/Mole-Package"

if [[ ! -d "$MOLE_PKG/bin" || ! -d "$MOLE_PKG/lib" ]]; then
    printf '%s\n' "错误：找不到 Mole-Package/ 目录，请确保本脚本与 Mole-Package 同级。" >&2; exit 1
fi
if [[ ! -f "$MOLE_PKG/bin/mole" || ! -f "$MOLE_PKG/lib/core/common.sh" ]]; then
    printf '%s\n' "错误：Mole-Package 不完整（缺少 bin/mole 或 lib/core/common.sh）。" >&2; exit 1
fi

MOLE_ROOT="$HOME/.config/mole"
MO_BIN="$MOLE_ROOT/bin"
LIB="$MOLE_ROOT/lib"
LOCAL_BIN="$HOME/.local/bin"
ALIAS="$LOCAL_BIN/mo"

# 1. 安装完整 CLI（主脚本 + 全部子命令 + go 二进制 + lib）
printf '安装 mole CLI …\n'
mkdir -p "$MO_BIN" "$LIB" "$LOCAL_BIN"

# 就地升级：先清空旧 bin/lib，避免残留失效脚本
if [[ -d "$MO_BIN" && "$MO_BIN" != "/" ]]; then
    find "$MO_BIN" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true
fi
if [[ -d "$LIB" && "$LIB" != "/" ]]; then
    find "$LIB" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true
fi

cp -R "$MOLE_PKG/bin/." "$MO_BIN/"
cp -R "$MOLE_PKG/lib/." "$LIB/"
chmod -R u+rwX,go+rX "$MO_BIN" "$LIB"
chmod a+x "$MO_BIN"/*.sh "$MO_BIN/mole" 2>/dev/null || true
chmod a+x "$MO_BIN/analyze-go" "$MO_BIN/status-go" 2>/dev/null || true
printf '  → %s\n' "$MO_BIN/mole"

# 2. 创建 mo alias（运行时按 $HOME 定位，不写死绝对路径）
cat > "$ALIAS" <<'EOF'
#!/bin/bash
# Mole alias: locate the installed mole entrypoint at runtime.
set -euo pipefail
for candidate in \
    "$HOME/.config/mole/bin/mole" \
    "$HOME/.local/share/mole/bin/mole" \
    "/opt/mole/bin/mole" \
    "/opt/homebrew/bin/mole" \
    "/usr/local/bin/mole"; do
    if [ -x "$candidate" ]; then
        exec "$candidate" "$@"
    fi
done
printf '%s\n' "mo: 找不到已安装的 mole，请重新运行 install.sh" >&2
exit 127
EOF
chmod a+x "$ALIAS"
printf '  → %s\n' "$ALIAS"

# 3. PATH 配置提示
ZSHRC="$HOME/.zshrc"
if ! grep -qF "$LOCAL_BIN" "$ZSHRC" 2>/dev/null; then
    printf '\n请将以下行加入 %s：\n\n    export PATH="%s:$PATH"\n\n然后运行 source ~/.zshrc。\n' "$ZSHRC" "$LOCAL_BIN"
fi

# 4. 验证（直接验证安装路径，不依赖当前 shell 的 PATH 缓存）
if "$MO_BIN/mole" --version > /dev/null 2>&1; then
    printf '\n✓ 安装完成！运行 "mo" 或 "%s" 即可使用。\n' "$MO_BIN/mole"
    if "$ALIAS" --version > /dev/null 2>&1; then
        printf '✓ mo 别名可用。\n'
    else
        printf '! mo 别名运行异常，可直接使用 %s/mole。\n' "$MO_BIN" >&2
    fi
    printf '\n下一步：启动 Web 面板\n\n    ./start-panel.sh\n\n'
    printf '浏览器打开 http://127.0.0.1:8791 即可；首次打开会自动把 MoleClis.app 装进「应用程序」，\n'
    printf '之后从 Dock / 启动台直接点开即可，无需再开终端。\n'
else
    printf '\n✗ mole 安装后无法运行，请把上面的报错反馈给维护者。\n' >&2
    exit 1
fi
