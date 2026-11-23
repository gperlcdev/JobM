#!/usr/bin/env bash
# 部门周任务管理 · 启动器
# 双击运行（或 ./启动任务管理工具.sh）：启动本地存储服务并自动打开浏览器
# 数据保存在同目录 task-data.json，整个文件夹可跨电脑拷贝使用
cd "$(dirname "$0")"
exec python3 task-server.py
