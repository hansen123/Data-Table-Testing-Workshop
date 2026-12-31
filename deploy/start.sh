#!/bin/bash
# 内网启动。默认只绑回环；要对局域网开放需同时设置 DG_API_TOKEN 与 DG_ALLOW_LAN=true，
# 否则脚本直接拒绝以非回环地址启动（服务无账号体系，暴露即等于把执行/改配置能力交出去）。
# 真库只读核验前务必设置 DG_ALLOWED_HOSTS 白名单（逗号分隔），否则只允许 localhost/sqlite。
cd "$(dirname "$0")"
export DG_ALLOWED_HOSTS="${DG_ALLOWED_HOSTS:-localhost,127.0.0.1}"
export DG_FORCE_ROLLBACK="${DG_FORCE_ROLLBACK:-true}"   # 执行完强制回滚，真库不留痕
export DG_LLM_MODE="${DG_LLM_MODE:-mock}"              # 内网模型未接入前用离线引擎
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8010}"

case "$HOST" in
  127.0.0.1|localhost|::1) ;;
  *)
    if [ -z "${DG_API_TOKEN:-}" ]; then
      echo "拒绝启动：HOST=$HOST 将监听非回环地址，但未设置 DG_API_TOKEN。" >&2
      echo "服务没有账号体系，直接暴露到局域网等于开放执行 SQL / 改配置能力。" >&2
      echo "如需局域网共享：请设置 DG_API_TOKEN=<随机长串> 与 DG_ALLOW_LAN=true 后重试；" >&2
      echo "或保持 HOST=127.0.0.1 并在前面加带认证的反向代理。" >&2
      exit 1
    fi
    export DG_ALLOW_LAN="${DG_ALLOW_LAN:-true}"
    echo "注意：已开启局域网监听（DG_ALLOW_LAN=$DG_ALLOW_LAN），/api 请求需携带 X-API-Token 或 Authorization: Bearer"
    ;;
esac

echo "启动 http://$HOST:$PORT （DG_ALLOWED_HOSTS=$DG_ALLOWED_HOSTS）"
exec .venv/bin/python -m uvicorn app.main:app --host "$HOST" --port "$PORT"
