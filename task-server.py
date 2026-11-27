#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JobM · 网络版任务管理服务

作用：
    1. 局域网内共享同一份任务数据（task-data.json）
    2. 启动者 = 系统管理员（全部权限）；其他成员按姓名登录，仅能更新自己负责的任务状态
    3. 只开放白名单接口，绝不暴露 task-data.json / 配置文件

用法：
    python3 task-server.py
    或双击 start.sh

环境变量（可选）：
    JOBM_ADMIN_PASSWORD  指定管理员密码（不设则自动生成并写入 jobm-config.json）
    JOBM_PORT            指定端口（默认 8765，被占用时自动向后找）
    JOBM_HOST            指定监听地址（默认 0.0.0.0，即允许局域网访问）

权限模型：
    管理员  ：新增 / 编辑 / 删除任务、维护分类与负责人、导入导出备份、手动结转
    普通成员：查看全部任务；仅更新「负责人 = 自己」的任务状态（含自动填实际完成日期）

接口：
    GET  /api/session      当前会话
    GET  /api/identities   可选身份列表（未登录可访问，仅姓名）
    POST /api/login        登录 {password} 或 {name}
    POST /api/logout       退出
    GET  /api/data         读取全部数据（需登录）
    PUT  /api/data         整体覆盖写入（仅管理员）
    POST /api/status       单条状态更新（管理员 / 普通成员本人任务）
"""
import hmac
import json
import os
import secrets
import socket
import sys
import threading
import time
import webbrowser
from datetime import date
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE, 'task-data.json')
HTML_FILE = os.path.join(BASE, 'jobm.html')
CONFIG_FILE = os.path.join(BASE, 'jobm-config.json')

HOST = os.environ.get('JOBM_HOST', '0.0.0.0')
PORT_BASE = int(os.environ.get('JOBM_PORT', '8765') or 8765)
COOKIE_NAME = 'jobm_session'
SESSION_TTL = 7 * 24 * 3600
STATUS_KEYS = ('todo', 'doing', 'blocked', 'done', 'canceled')

_lock = threading.RLock()
_sessions = {}
_login_attempts = {}


# ---------------- 配置 / 数据 ----------------

def initial_state():
    return {
        "tasks": [],
        "categories": ["重点工作", "日常工作", "专项任务", "会议汇报", "协调配合", "其他"],
        "owners": [],
        "meta": {"seeded": False}
    }


def load_config():
    cfg = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception as e:
            print('[警告] 读取 jobm-config.json 失败：%s' % e)

    env_pwd = os.environ.get('JOBM_ADMIN_PASSWORD')
    pwd = env_pwd or cfg.get('adminPassword')
    source = '环境变量 JOBM_ADMIN_PASSWORD' if env_pwd else '配置文件'
    if not pwd:
        pwd = secrets.token_urlsafe(8)
        cfg['adminPassword'] = pwd
        source = '自动生成（已写入 jobm-config.json）'
        save_config(cfg)
    return cfg, str(pwd), source


def save_config(cfg):
    tmp = CONFIG_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_FILE)
        try:
            os.chmod(CONFIG_FILE, 0o600)
        except OSError:
            pass
    except OSError as e:
        print('[警告] 写入 jobm-config.json 失败：%s' % e)


def read_data():
    with _lock:
        if os.path.exists(DATA_FILE):
            try:
                with open(DATA_FILE, 'r', encoding='utf-8') as f:
                    d = json.load(f)
                if isinstance(d, dict) and isinstance(d.get('tasks'), list):
                    return d
            except Exception as e:
                print('[警告] task-data.json 读取失败：%s' % e)
    return initial_state()


def write_data(data):
    raw = json.dumps(data, ensure_ascii=False, indent=2)
    tmp = DATA_FILE + '.tmp'
    with _lock:
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(raw)
        os.replace(tmp, DATA_FILE)


def monday_of_today():
    t = date.today()
    return (t.fromordinal(t.toordinal() - t.weekday())).isoformat()


def auto_carry(data):
    """系统行为：把过往未完成的任务延续到本周（与前端原逻辑一致）"""
    target = monday_of_today()
    changed = False
    for t in data.get('tasks', []):
        if t.get('status') in ('done', 'canceled'):
            continue
        weeks = t.get('weeks') or []
        if not weeks:
            weeks = [target]
            t['weeks'] = weeks
            changed = True
        last = weeks[-1]
        if last < target:
            w = last
            guard = 0
            while w < target and guard < 520:
                try:
                    y, m, d = map(int, w.split('-'))
                    nxt = date(y, m, d).fromordinal(date(y, m, d).toordinal() + 7).isoformat()
                except Exception:
                    break
                if nxt not in weeks:
                    weeks.append(nxt)
                w = nxt
                guard += 1
                changed = True
            t['updatedAt'] = int(time.time() * 1000)
    if changed:
        write_data(data)
    return data


def known_names(data):
    names = []
    for n in list(data.get('owners') or []):
        if isinstance(n, str) and n.strip() and n not in names:
            names.append(n.strip())
    for t in data.get('tasks', []):
        n = (t.get('owner') or '').strip()
        if n and n not in names:
            names.append(n)
    return names


# ---------------- 会话 ----------------

def new_session(role, name):
    token = secrets.token_urlsafe(24)
    with _lock:
        _sessions[token] = {'role': role, 'name': name, 'ts': time.time()}
    return token


def session_of(handler):
    raw = handler.headers.get('Cookie', '')
    if not raw:
        return None
    try:
        jar = SimpleCookie()
        jar.load(raw)
        morsel = jar.get(COOKIE_NAME)
        token = morsel.value if morsel else None
    except Exception:
        return None
    if not token:
        return None
    with _lock:
        s = _sessions.get(token)
        if not s:
            return None
        if time.time() - s['ts'] > SESSION_TTL:
            _sessions.pop(token, None)
            return None
        s['ts'] = time.time()
        return dict(s)


def cookie_header(token):
    return '%s=%s; Path=/; HttpOnly; SameSite=Lax' % (COOKIE_NAME, token)


def expired_cookie_header():
    return '%s=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0' % COOKIE_NAME


def origin_ok(handler):
    origin = handler.headers.get('Origin')
    if not origin:
        return True
    host = handler.headers.get('Host', '')
    return origin.rstrip('/').split('://', 1)[-1] == host


# ---------------- HTTP 处理 ----------------

class Handler(BaseHTTPRequestHandler):
    server_version = 'JobM/2.0'
    # 使用 HTTP/1.0：每次响应后关闭连接，避免被拒绝的 POST/PUT 请求体
    # 在长连接上污染下一条请求（本工具请求量极小，无性能影响）
    protocol_version = 'HTTP/1.0'
    admin_password = ''

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def _discard_body(self):
        """提前返回（401/403/404 等）时丢弃未读请求体，避免污染长连接上的下一条请求"""
        if self.command in ('POST', 'PUT', 'PATCH') and not getattr(self, '_body_read', False):
            try:
                n = int(self.headers.get('Content-Length') or 0)
            except ValueError:
                n = 0
            if 0 < n <= 8 * 1024 * 1024:
                try:
                    self.rfile.read(n)
                except Exception:
                    pass
            self._body_read = True
            self.close_connection = True

    def _json(self, obj, status=200, cookie=None):
        self._discard_body()
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _empty(self, status=204, cookie=None):
        self._discard_body()
        self.send_response(status)
        self.send_header('Content-Length', '0')
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()

    def _body(self):
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            return None
        if length <= 0 or length > 8 * 1024 * 1024:
            return None
        try:
            raw = self.rfile.read(length)
            self._body_read = True
            return json.loads(raw.decode('utf-8'))
        except Exception:
            self._body_read = True
            return None

    def _require(self):
        s = session_of(self)
        if not s:
            self._json({'error': '未登录或会话已过期'}, 401)
            return None
        return s

    def do_GET(self):
        path = self.path.split('?', 1)[0]

        if path == '/api/session':
            s = session_of(self)
            self._json({'authenticated': bool(s),
                        'role': s['role'] if s else 'guest',
                        'name': s['name'] if s else ''})
            return

        if path == '/api/identities':
            self._json({'names': known_names(read_data())})
            return

        if path == '/api/data':
            if not self._require():
                return
            self._json(auto_carry(read_data()))
            return

        # 只放行 HTML 本身，task-data.json / jobm-config.json 等一律 404
        if path in ('/', '/jobm.html', '/index.html'):
            try:
                with open(HTML_FILE, 'rb') as f:
                    body = f.read()
            except OSError:
                self._empty(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        self._empty(404)

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        if not origin_ok(self):
            self._json({'error': '来源校验失败'}, 403)
            return

        if path == '/api/login':
            body = self._body()
            if not isinstance(body, dict):
                self._json({'error': '请求格式错误'}, 400)
                return

            ip = self.client_address[0]
            now = time.time()
            with _lock:
                cnt, ts = _login_attempts.get(ip, (0, now))
                if now - ts > 60:
                    cnt, ts = 0, now
                cnt += 1
                _login_attempts[ip] = (cnt, ts)
            if cnt > 12:
                self._json({'error': '尝试次数过多，请 1 分钟后再试'}, 429)
                return

            if 'password' in body:
                pwd = str(body.get('password') or '')
                if not hmac.compare_digest(pwd, self.admin_password):
                    print('[登录失败] 管理员密码错误 · %s' % ip)
                    self._json({'error': '管理员密码不正确'}, 401)
                    return
                token = new_session('admin', '管理员')
                print('[登录] 管理员 · %s' % ip)
            else:
                name = str(body.get('name') or '').strip()
                if not name or len(name) > 32:
                    self._json({'error': '请选择有效身份'}, 400)
                    return
                if name not in known_names(read_data()):
                    print('[登录失败] 未知身份 %s · %s' % (name, ip))
                    self._json({'error': '该身份不存在，请联系管理员先添加负责人'}, 403)
                    return
                token = new_session('user', name)
                print('[登录] 成员 %s · %s' % (name, ip))

            with _lock:
                _login_attempts.pop(ip, None)
            self._json({'session': {'role': 'admin' if 'password' in body else 'user',
                                    'name': '管理员' if 'password' in body else str(body.get('name')).strip()}},
                       200, cookie_header(token))
            return

        if path == '/api/logout':
            raw = self.headers.get('Cookie', '')
            try:
                jar = SimpleCookie(); jar.load(raw)
                m = jar.get(COOKIE_NAME)
                if m:
                    with _lock:
                        _sessions.pop(m.value, None)
            except Exception:
                pass
            self._empty(204, expired_cookie_header())
            return

        if path == '/api/status':
            s = self._require()
            if not s:
                return
            body = self._body()
            if not isinstance(body, dict):
                self._json({'error': '请求格式错误'}, 400)
                return
            status = body.get('status')
            if status not in STATUS_KEYS:
                self._json({'error': '无效状态'}, 400)
                return
            tid = str(body.get('id') or '')
            with _lock:
                data = read_data()
                task = next((t for t in data.get('tasks', []) if t.get('id') == tid), None)
                if not task:
                    self._json({'error': '任务不存在'}, 404)
                    return
                if s['role'] != 'admin' and (task.get('owner') or '').strip() != s['name']:
                    print('[越权拦截] %s 尝试修改他人任务 %s' % (s['name'], tid))
                    self._json({'error': '只能更新自己负责的任务状态'}, 403)
                    return
                task['status'] = status
                task['updatedAt'] = int(time.time() * 1000)
                if status == 'done' and not task.get('actual'):
                    task['actual'] = date.today().isoformat()
                write_data(data)
            self._json({'task': task})
            return

        self._empty(404)

    def do_PUT(self):
        path = self.path.split('?', 1)[0]
        if path != '/api/data':
            self._empty(404)
            return
        s = self._require()
        if not s:
            return
        if not origin_ok(self):
            self._json({'error': '来源校验失败'}, 403)
            return
        if s['role'] != 'admin':
            print('[越权拦截] %s 尝试整体写入数据' % s['name'])
            self._json({'error': '普通成员无权修改任务数据，只能更新本人任务状态'}, 403)
            return
        data = self._body()
        if not isinstance(data, dict) or not isinstance(data.get('tasks'), list):
            self._json({'error': '数据格式错误'}, 400)
            return
        write_data(data)
        self._empty(204)

    def log_message(self, fmt, *args):
        pass


def lan_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith('127.'):
            ips.append(ip)
    except Exception:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith('127.') and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips


def main():
    if not os.path.exists(HTML_FILE):
        print('未找到 jobm.html，请把本脚本与 HTML 放在同一目录。')
        input('按回车退出...')
        sys.exit(1)

    _, admin_password, source = load_config()
    Handler.admin_password = admin_password

    srv = None
    port = PORT_BASE
    for p in range(PORT_BASE, PORT_BASE + 12):
        try:
            srv = ThreadingHTTPServer((HOST, p), Handler)
            port = p
            break
        except OSError:
            continue
    if srv is None:
        srv = ThreadingHTTPServer((HOST, 0), Handler)
        port = srv.server_address[1]

    local_url = 'http://127.0.0.1:%d/jobm.html' % port
    print('=' * 62)
    print('  JobM · 部门周任务管理 · 网络版')
    print('  管理员密码 : %s  （来源：%s）' % (admin_password, source))
    print('  数据文件   : %s' % DATA_FILE)
    print('  本机地址   : %s' % local_url)
    for ip in lan_ips():
        print('  同事访问   : http://%s:%d/jobm.html' % (ip, port))
    print('  身份说明   : 启动者用管理员密码登录；同事选择自己的姓名登录，仅可更新本人任务状态')
    print('  安全说明   : task-data.json 与配置文件不对外提供，已做权限校验')
    print('  退出       : 关闭本窗口或 Ctrl+C')
    print('=' * 62)

    threading.Timer(0.6, lambda: webbrowser.open(local_url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n已退出。')
    finally:
        srv.server_close()


if __name__ == '__main__':
    main()
