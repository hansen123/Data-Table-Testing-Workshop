#!/bin/bash
# 内网离线安装：不联网，全部依赖来自随包 wheels/。
# 用法：bash install.sh            （核心依赖）
#       WITH_DB=1 bash install.sh  （额外装 Oracle/MySQL/PG 真库驱动）
#       PYTHON=python3.9 bash install.sh  （指定解释器）
#
# 麒麟/Debian 系 python3 常缺 ensurepip（pip 引导被拆到 python3-venv 包），
# 离线装不了该包：回退 `venv --without-pip`，再用随包 pip wheel 以 zip 方式引导 pip。
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
echo "== 解释器 =="; "$PY" -V
"$PY" - <<'EOF'
import sys
assert sys.version_info >= (3, 8), "需要 Python >= 3.8（pydantic2/fastapi 下限）"
EOF
echo "== 建 venv =="
if ! "$PY" -m venv .venv 2>/tmp/venv_err.log; then
  echo "[warn] 标准 venv 失败（多为缺 ensurepip），回退 --without-pip："
  cat /tmp/venv_err.log | head -3
  "$PY" -m venv --without-pip .venv
fi
VPY=.venv/bin/python
if [ ! -x .venv/bin/pip ]; then
  echo "== 离线引导 pip（zip 运行随包 pip wheel）=="
  PIP_WHL=$(ls wheels/pip-*.whl 2>/dev/null | head -1)
  [ -n "$PIP_WHL" ] || { echo "[FAIL] wheels/ 缺 pip wheel，无法离线引导"; exit 1; }
  "$VPY" "$PIP_WHL/pip" install --no-index --find-links wheels pip setuptools wheel
fi
echo "== 离线装核心依赖 =="
.venv/bin/pip install --no-index --find-links wheels -r requirements.txt
if [ "${WITH_DB:-0}" = "1" ]; then
  echo "== 离线装真库驱动（Oracle/MySQL/PG）=="
  .venv/bin/pip install --no-index --find-links wheels-db oracledb pymysql psycopg2-binary
fi
echo "== 预检 =="
"$VPY" preflight.py
echo "安装完成。启动：bash start.sh"