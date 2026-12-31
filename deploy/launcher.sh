#!/bin/bash
# 双击快捷方式入口：服务没起就后台拉起，起来后打开浏览器。
cd "$(dirname "$0")"
PORT="${PORT:-8010}"
URL="http://127.0.0.1:${PORT}"
mkdir -p logs
if ! curl -s -o /dev/null --max-time 2 "$URL/api/meta"; then
  export DG_ALLOWED_HOSTS="${DG_ALLOWED_HOSTS:-localhost,127.0.0.1}"
  export DG_FORCE_ROLLBACK="${DG_FORCE_ROLLBACK:-true}"
  export DG_LLM_MODE="${DG_LLM_MODE:-mock}"
  nohup .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
    >>logs/launcher.log 2>&1 &
  for _ in $(seq 1 30); do
    curl -s -o /dev/null --max-time 1 "$URL/api/meta" && break
    sleep 1
  done
fi
xdg-open "$URL"