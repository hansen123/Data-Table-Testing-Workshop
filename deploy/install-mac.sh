#!/bin/bash
# Mac 离线安装：不联网，全部依赖来自随包 wheels/（arm64 与 x86_64 混放，pip 按本机自动选）。
# 用法：bash install-mac.sh            （核心依赖）
#       WITH_DB=1 bash install-mac.sh  （额外装 Oracle/MySQL/PG 真库驱动）
#       PYTHON=python3.12 bash install-mac.sh  （指定解释器）
# 前提：目标机已有 python3 >= 3.9（CLT 自带 3.9.6 / python.org / brew 均可）。
set -e
cd "$(dirname "$0")"
# 随包二进制 wheel 下限 macOS 11（greenlet/universal2 标签），低版本装上也跑不起来
OSVER="$(sw_vers -productVersion 2>/dev/null || echo 0)"
if [ "${OSVER%%.*}" -lt 11 ]; then
  echo "[FAIL] 需要 macOS 11+（当前 $OSVER）：随包二进制 wheel 的下限"; exit 1
fi
PY="${PYTHON:-python3}"
echo "== 解释器 =="; "$PY" -V
"$PY" - <<'EOF'
import sys
assert sys.version_info >= (3, 9), "需要 Python >= 3.9（本包 wheel 下限 cp39）"
EOF
echo "== 建 venv =="
"$PY" -m venv .venv
echo "== 离线装核心依赖 =="
.venv/bin/pip install --no-index --find-links wheels -r requirements.txt
if [ "${WITH_DB:-0}" = "1" ]; then
  echo "== 离线装真库驱动（Oracle/MySQL/PG）=="
  .venv/bin/pip install --no-index --find-links wheels-db oracledb pymysql psycopg2-binary
fi
echo "== 预检 =="
.venv/bin/python preflight.py
# zip 属下载件，带 com.apple.quarantine；不清除则双击 .command 会被 Gatekeeper 拦。
# 仅作用于本包目录，安装时一次性执行。
echo "== 解隔离（仅本包目录）=="
xattr -dr com.apple.quarantine . 2>/dev/null || true
chmod +x 启动工坊.command launcher-mac.sh start.sh install-mac.sh service.sh 2>/dev/null || true
echo "安装完成。双击「启动工坊.command」或 bash start.sh"