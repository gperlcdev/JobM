#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JobM · 本地文件存储服务

作用：让任务数据保存到本脚本所在目录的 task-data.json 文件中，
      把整个文件夹拷贝到其他电脑即可继续使用。

用法：
    python3 task-server.py
    或双击（赋予执行权限后的）「start.sh」

说明：
    - 仅使用 Python 标准库，无需安装任何依赖（Python 3.7+）
    - 启动后会自动打开浏览器访问任务管理页面
    - 页面上的每次修改都会自动写入 task-data.json（临时文件原子替换，防损坏）
    - 关闭本窗口 / Ctrl+C 即退出服务；数据文件随时已落盘，放心关闭
"""
import json
import os
import sys
import threading
import webbrowser
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE, 'task-data.json')
HTML_FILE = os.path.join(BASE, 'jobm.html')


def initial_state():
    return {
        "tasks": [],
        "categories": ["重点工作", "日常工作", "专项任务", "会议汇报", "协调配合", "其他"],
        "owners": [],
        "meta": {"seeded": False}
    }


def read_data_bytes():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, 'rb') as f:
                return f.read()
        except OSError as e:
            print('读取 task-data.json 失败：%s' % e)
    return json.dumps(initial_state(), ensure_ascii=False).encode('utf-8')


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE, **kwargs)

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def do_GET(self):
        if self.path.split('?')[0] == '/api/data':
            body = read_data_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return super().do_GET()

    def do_PUT(self):
        if self.path.split('?')[0] != '/api/data':
            self.send_error(404)
            return
        try:
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length)
            data = json.loads(raw.decode('utf-8'))  # 校验是合法 JSON
            if not isinstance(data, dict) or 'tasks' not in data:
                raise ValueError('缺少 tasks 字段')
        except Exception:
            self.send_error(400, 'invalid json')
            return
        # 原子写入：先写临时文件再替换，避免写一半被截断
        tmp = DATA_FILE + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(raw.decode('utf-8'))
            os.replace(tmp, DATA_FILE)
        except OSError as e:
            self.send_error(500, 'write failed: %s' % e)
            return
        self.send_response(204)
        self.end_headers()

    def log_message(self, fmt, *args):
        pass  # 静默访问日志


def main():
    if not os.path.exists(HTML_FILE):
        print('未找到 jobm.html，请把本脚本与 HTML 放在同一目录。')
        input('按回车退出...')
        sys.exit(1)

    srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)  # 自动分配空闲端口
    port = srv.server_address[1]
    url = 'http://127.0.0.1:%d/jobm.html' % port

    print('=' * 56)
    print('  JobM · 部门周任务管理 · 文件存储模式')
    print('  数据文件 : %s' % DATA_FILE)
    print('  访问地址 : %s' % url)
    print('  关闭本窗口即退出服务（数据已随时落盘，可放心关闭）')
    print('=' * 56)

    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n已退出。')


if __name__ == '__main__':
    main()
