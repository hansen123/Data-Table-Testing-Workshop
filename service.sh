#!/usr/bin/env bash
# 把测试工具注册成 macOS 常驻服务（launchd）。
#
# 为什么需要：直接后台跑 uvicorn，进程挂在终端/会话上，会话结束就被清理。
# 注册成 launchd 服务后由系统托管，开机自启、异常退出自动拉起。
#
# 用法：
#   ./service.sh install     安装并启动
#   ./service.sh status      查看状态
#   ./service.sh logs        看日志
#   ./service.sh uninstall   停止并移除
set -euo pipefail

LABEL="cn.local.dg-testbench"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$DIR/.venv/bin/python"
PORT="${DG_PORT:-8770}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOGDIR="$DIR/logs"

usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }

cmd="${1:-}"
[ -z "$cmd" ] && usage

case "$cmd" in
install)
  [ -x "$PY" ] || { echo "找不到虚拟环境：$PY"; echo "先跑一次 ./run.sh 让它把依赖装好。"; exit 1; }
  mkdir -p "$LOGDIR" "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PY</string>
    <string>-m</string><string>uvicorn</string>
    <string>app.main:app</string>
    <string>--host</string><string>127.0.0.1</string>
    <string>--port</string><string>$PORT</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$LOGDIR/service.log</string>
  <key>StandardErrorPath</key><string>$LOGDIR/service.err</string>
</dict>
</plist>
PLIST_EOF
  # 已有同名服务先卸掉，否则 load 会报 already loaded
  launchctl unload "$PLIST" 2>/dev/null || true
  launchctl load "$PLIST"
  sleep 2
  if curl -s -o /dev/null --max-time 3 "http://127.0.0.1:$PORT/"; then
    echo "已启动：http://127.0.0.1:$PORT"
  else
    echo "服务已注册但暂时连不上，看日志：$LOGDIR/service.err"
  fi
  echo "开机自启已开启。要停用请跑 ./service.sh uninstall"
  ;;
status)
  if launchctl list | grep -q "$LABEL"; then
    echo "已注册（launchd）"
    launchctl list | grep "$LABEL" || true
  else
    echo "未注册为系统服务"
  fi
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$PORT/" || echo 000)"
  echo "端口 $PORT 响应：$code"
  ;;
logs)
  tail -n 40 "$LOGDIR/service.log" 2>/dev/null || echo "还没有日志"
  echo "--- 错误输出 ---"
  tail -n 20 "$LOGDIR/service.err" 2>/dev/null
  ;;
uninstall)
  launchctl unload "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "已停止并移除开机自启。日志保留在 $LOGDIR"
  ;;
*)
  usage
  ;;
esac
