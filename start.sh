#!/usr/bin/env bash
# 启动网页控制台。第一次运行会自动建虚拟环境、装依赖、下载 Chromium。
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  echo "首次运行：正在创建虚拟环境并安装依赖，大概几分钟…"
  python3 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
  .venv/bin/python -m playwright install chromium
fi

echo "控制台地址：http://127.0.0.1:8787"
exec .venv/bin/python -m sparkflow
