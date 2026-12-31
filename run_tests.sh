#!/bin/bash
# 跑回归测试。不依赖 pytest：内网离线环境也能直接执行。
set -e
cd "$(dirname "$0")"
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"
exec "$PY" -m unittest discover -s tests -t . -v
