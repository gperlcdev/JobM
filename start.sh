#!/usr/bin/env bash
# JobM · 网络版启动器
# 双击运行：启动局域网服务，自动打开浏览器，并打印管理员密码与同事访问地址
# 数据仍保存在同目录 task-data.json；管理员密码保存在 jobm-config.json（不入库）
cd "$(dirname "$0")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "未找到 python3，请先安装 Python 3.7 或以上版本。"
  exit 1
fi

exec python3 task-server.py
