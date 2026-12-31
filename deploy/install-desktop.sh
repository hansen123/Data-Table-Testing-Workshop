#!/bin/bash
# 在麒麟/UKUI 桌面放一个双击即开的快捷方式（启动服务 + 打开浏览器）。
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
DESK="${XDG_DESKTOP_DIR:-$HOME/桌面}"
[ -d "$DESK" ] || DESK="$HOME/Desktop"
mkdir -p "$DESK"
FILE="$DESK/数据表处理测试工坊.desktop"
cat > "$FILE" <<EOF
[Desktop Entry]
Type=Application
Name=数据表处理测试工坊
Comment=双击启动并打开 http://127.0.0.1:8010
Exec=bash "$DIR/launcher.sh"
Icon=web-browser
Terminal=false
Categories=Development;
EOF
chmod +x "$FILE" "$DIR/launcher.sh"
# UKUI/GNOME 对未信任 .desktop 双击会拦；标记信任（无 gio 则跳过，首次双击手动允许）
if command -v gio >/dev/null 2>&1; then
  gio set "$FILE" metadata::trusted true 2>/dev/null || true
fi
echo "快捷方式已放到：$FILE"
echo "双击即启动服务并打开 http://127.0.0.1:8010"