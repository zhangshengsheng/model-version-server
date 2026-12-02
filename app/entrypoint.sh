#!/bin/sh
# 容器入口：拉起 http-server 与周期版本扫描调度器
set -e

echo "[entrypoint] TZ=${TZ} SCAN_ROOT=${SCAN_ROOT} SCAN_INTERVAL_HOURS=${SCAN_INTERVAL_HOURS} HTTP_PORT=${HTTP_PORT}"

# 确保服务根目录存在（挂载未生效时兜底）
mkdir -p "${SCAN_ROOT:-/public}"

# exec 让 python 成为 PID 1，收到 SIGTERM 时能优雅退出
exec python3 /app/scheduler.py
