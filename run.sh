#!/bin/bash
# 一键启动：自动建虚拟环境、装依赖、起服务
# 用法：  ./run.sh          默认 8770 端口
#        ./run.sh 9000     指定端口

set -e
cd "$(dirname "$0")"

PORT="${1:-8770}"
PY=".venv/bin/python"

echo "== 数据表处理测试工坊 =============================="

# 1. 虚拟环境
if [ ! -x "$PY" ]; then
  echo "[1/3] 创建虚拟环境 .venv"
  python3 -m venv .venv
else
  echo "[1/3] 虚拟环境已存在，跳过"
fi

# 2. 依赖（首次或 requirements 变更后安装）
if ! "$PY" -c "import fastapi, sqlalchemy, httpx, uvicorn" 2>/dev/null; then
  echo "[2/3] 安装依赖（首次约需 1-3 分钟）"
  "$PY" -m pip install -q --upgrade pip
  "$PY" -m pip install -q -r requirements.txt
else
  echo "[2/3] 依赖已就绪，跳过"
fi

# 3. 启动
echo "[3/3] 启动服务"
echo ""
echo "     浏览器打开：http://127.0.0.1:${PORT}"
echo "     停止服务：  Ctrl + C"
echo ""
exec "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT"
