#!/bin/bash
# 双击即启动服务并打开浏览器。Terminal 会执行本脚本；实际逻辑在 launcher-mac.sh。
cd "$(dirname "$0")"
exec bash launcher-mac.sh