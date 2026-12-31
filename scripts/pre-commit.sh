#!/bin/bash
# 提交前回归：单元测试 + 前端语法检查。
# 冒烟（smoke_test.py）依赖运行中的服务，手动跑：.venv/bin/python smoke_test.py
# 安装：cp scripts/pre-commit.sh .git/hooks/pre-commit && chmod +x .git/hooks/pre-commit
set -e
cd "$(git rev-parse --show-toplevel)"
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"
"$PY" -m unittest discover -s tests -t . -q
command -v node >/dev/null && node --check web/app.js