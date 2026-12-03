#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""URL 门禁：前置反向代理。

http-server 本身是纯静态文件服务，不支持任何 URL 校验/改写。本模块在它前面
充当一层门禁：

    客户端 --(带 token 的 URL)--> 门禁(:8080) --校验通过--> http-server(:8081)

行为：
  - 请求 URL 带正确的 ?<PARAM>=<VALUE>  -> 原样转发给上游，返回上游响应
  - 不带 / 带错                        -> 按配置返回 404 空页面（不泄露任何信息）

之所以用 404 而非 403：对外完全不可见，且不告诉探测者"这里需要鉴权"。

实现说明：
  - 仅依赖标准库，无需额外装包
  - 透传上游全部响应头与状态码，不破坏 http-server 的 ETag / 304 / Range 语义
  - 透传请求方法、请求体、Content-Type，支持 POST 下载场景
"""

from __future__ import print_function

import os
import socketserver
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs, quote

import web_auth

# 逐跳首部（hop-by-hop headers）：转发时必须剥离，否则连接会串味
HOP_BY_HOP = frozenset([
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
])


def log(message):
    sys.stdout.write("[%s] [gate] %s\n" % (_now(), message))
    sys.stdout.flush()


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class GateConfig(object):
    """门禁配置，全部来自环境变量。"""

    def __init__(self, env=None):
        env = env or os.environ
        # 校验用的参数名与期望值；VALUE 为空表示"只校验参数存在，不校验值"
        self.param = env.get("GATE_PARAM", "token").strip()
        self.value = env.get("GATE_VALUE", "").strip()
        # 放行的路径前缀（逗号分隔），如 /health,/favicon.ico
        self.allow_paths = tuple(
            p.strip() for p in env.get("GATE_ALLOW_PATHS", "").split(",") if p.strip()
        )
        # 隐藏根目录：开启后访问 "/" 直接返回 404，避免暴露模型目录列表
        self.hide_root = env.get("GATE_HIDE_ROOT", "").strip().lower() in ("1", "true", "yes", "on")
        # 上游 http-server 地址
        self.upstream_host = env.get("GATE_UPSTREAM_HOST", "127.0.0.1").strip()
        self.upstream_port = int(env.get("GATE_UPSTREAM_PORT", "8081"))
        # 门禁自身监听
        self.listen_host = env.get("GATE_LISTEN_HOST", "0.0.0.0").strip()
        self.listen_port = int(env.get("GATE_LISTEN_PORT", "8080"))
        # 日志是否记录每次被拦截的请求
        self.log_rejects = env.get("GATE_LOG_REJECTS", "1").strip().lower() in ("1", "true", "yes")
        # 登录认证（AUTH_USER + AUTH_PASSWORD 同时非空才启用）
        self.auth = web_auth.AuthConfig(env)
        self.captcha = web_auth.CaptchaStore(ttl=self.auth.captcha_ttl)

    @property
    def auth_enabled(self):
        return self.auth.enabled

    @property
    def enabled(self):
        """门禁是否启用：登录认证、待初始化、旧 token、隐藏根目录任一即可。

        仅开启 GATE_HIDE_ROOT 时，门禁以纯反向代理模式运行（不校验登录/token），
        专门负责把 "/" 变成 404。
        """
        return (self.auth.enabled or self.auth.needs_setup
                or bool(self.param) or self.hide_root)

    def is_hidden_root(self, path):
        """根目录是否被隐藏：仅精确匹配 "/"（带 query 也算根目录）。"""
        return self.hide_root and path == "/"

    def is_allowed_path(self, path):
        """免校验路径：精确匹配或以 '/' 分隔的前缀匹配。"""
        for allowed in self.allow_paths:
            if allowed == path or path.startswith(allowed.rstrip("/") + "/"):
                return True
            if allowed.endswith("/") and path.startswith(allowed):
                return True
        return False

    def check(self, path, query_string):
        """校验请求是否放行。

        返回 (是否放行, 原因描述)。
        """
        if self.is_allowed_path(path):
            return True, "allow_path"

        if not self.param:
            # 未配置参数名 -> 不做校验，直接放行
            return True, "no_param_configured"

        params = parse_qs(query_string or "", keep_blank_values=True)
        values = params.get(self.param)
        if not values:
            return False, "missing_param"

        if not self.value:
            # 只要求参数存在
            return True, "param_present"

        if self.value in values:
            return True, "param_ok"
        return False, "param_mismatch"

    def token_ok(self, path, query_string):
        """旧 token 门禁是否放行（未配置 GATE_PARAM 时恒为 False）。

        登录模式下仍接受它，方便下游程序无会话直接拉取 version.json。
        """
        if not self.param:
            return False
        values = parse_qs(query_string or "", keep_blank_values=True).get(self.param)
        if not values:
            return False
        return True if not self.value else self.value in values


class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    """多线程 HTTP 服务器。

    兼容写法：标准库的 http.server.ThreadingHTTPServer 是 Python 3.7+ 才有的，
    这里用 MixIn 自行组合，保持对 Python 3.6 的兼容。
    """

    daemon_threads = True
    allow_reuse_address = True


class GateHandler(BaseHTTPRequestHandler):
    """处理请求：先校验，不通过直接 404，通过则转发上游。"""

    server_version = "ModelVersionGate/1.0"
    protocol_version = "HTTP/1.1"
    config = None  # 由 serve() 注入

    def log_message(self, fmt, *args):
        """接管默认的 stderr 日志，改为统一格式输出到 stdout。"""
        log(fmt % args)

    def _reject(self, reason, path):
        if self.config.log_rejects:
            log("拒绝 %s %s (原因: %s)" % (self.command, path, reason))
        # 404 + 空 body：对外完全不可见
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    # ---------- 认证相关响应 ----------

    def _send(self, status, body=b"", content_type="text/plain; charset=utf-8",
              extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _redirect(self, location, set_cookie=None):
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()

    def _session_ok(self):
        token = web_auth.parse_cookies(self.headers.get("Cookie")).get(web_auth.COOKIE_NAME)
        return self.config.auth.verify_session(token)

    def _handle_auth(self, parsed):
        """内部认证路径：初始化、登录页、验证码、退出。"""
        if not (self.config.auth_enabled or self.config.auth.needs_setup):
            self._reject("auth_disabled", parsed.path)
            return

        if parsed.path == web_auth.AUTH_PREFIX + "/captcha":
            self._serve_captcha(parsed)
        elif parsed.path == web_auth.AUTH_PREFIX + "/setup":
            if self.command == "POST":
                self._do_setup(parsed)
            else:
                self._serve_setup(parsed)
        elif parsed.path == web_auth.AUTH_PREFIX + "/login":
            if self.command == "POST":
                self._do_login(parsed)
            else:
                self._serve_login(parsed)
        elif parsed.path == web_auth.AUTH_PREFIX + "/logout":
            self._redirect(web_auth.AUTH_PREFIX + "/login", web_auth.clear_cookie())
        else:
            self._reject("unknown_auth_path", parsed.path)

    def _serve_setup(self, parsed):
        params = parse_qs(parsed.query or "")
        next_path = web_auth.safe_next((params.get("next") or [""])[0])
        if self.config.auth_enabled:
            # 已初始化（或已用环境变量配置账号），初始化页不再可用
            self._redirect("%s/login?next=%s" % (
                web_auth.AUTH_PREFIX, quote(next_path, safe="/")))
            return
        token, _code = self.config.captcha.new()
        self._send(200, web_auth.render_setup_page(next_path, token),
                   "text/html; charset=utf-8", {"Cache-Control": "no-store"})

    def _do_setup(self, parsed):
        if self.config.auth_enabled:
            self._redirect(web_auth.AUTH_PREFIX + "/login")
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > web_auth.MAX_FORM_BYTES:
            self._send(400, "请求格式错误", "text/plain; charset=utf-8")
            return

        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"),
                        keep_blank_values=True)

        def field(name):
            return (form.get(name) or [""])[0]

        username = field("username").strip()
        password = field("password")
        confirm = field("confirm")
        next_path = web_auth.safe_next(field("next"))
        client_ip = self.client_address[0]

        error = ""
        if not self.config.captcha.verify(field("captcha_token"), field("captcha")):
            error = "验证码错误或已过期，请重新输入"
        elif len(username) < 2 or len(username) > 64:
            error = "用户名长度需为 2-64 个字符"
        elif len(password) < 8 or len(password) > 128:
            error = "密码长度需为 8-128 位"
        elif password != confirm:
            error = "两次输入的密码不一致"

        if error:
            token, _code = self.config.captcha.new()
            self._send(400, web_auth.render_setup_page(
                next_path, token, error, username),
                "text/html; charset=utf-8", {"Cache-Control": "no-store"})
            return

        try:
            created = self.config.auth.set_credentials(username, password)
        except OSError as exc:
            log("初始化失败: 写入 %s 出错: %s" % (
                self.config.auth.config_path, exc))
            token, _code = self.config.captcha.new()
            self._send(500, web_auth.render_setup_page(
                next_path, token, "保存账号失败，请检查配置目录权限", username),
                "text/html; charset=utf-8", {"Cache-Control": "no-store"})
            return

        if not created:
            # 并发初始化：已被另一个请求抢先写入
            self._redirect(web_auth.AUTH_PREFIX + "/login")
            return

        log("初始化完成: 用户 %s (%s)，配置已保存到 %s" % (
            username, client_ip, self.config.auth.config_path))
        session = self.config.auth.issue_session()
        self._redirect(next_path, web_auth.session_cookie(
            session, self.config.auth.session_max_age()))

    def _serve_login(self, parsed):
        params = parse_qs(parsed.query or "")
        next_path = web_auth.safe_next((params.get("next") or [""])[0])
        if self.config.auth.needs_setup:
            self._redirect("%s/setup?next=%s" % (
                web_auth.AUTH_PREFIX, quote(next_path, safe="/")))
            return
        if self._session_ok():
            self._redirect(next_path)
            return
        token, _code = self.config.captcha.new()
        self._send(200, web_auth.render_login_page(next_path, token),
                   "text/html; charset=utf-8", {"Cache-Control": "no-store"})

    def _serve_captcha(self, parsed):
        params = parse_qs(parsed.query or "")
        token = (params.get("t") or [""])[0]
        code = self.config.captcha.get(token)
        if not code:
            self._send(404, b"", "text/plain; charset=utf-8",
                       {"Cache-Control": "no-store"})
            return
        self._send(200, web_auth.render_captcha(code), "image/png",
                   {"Cache-Control": "no-store"})

    def _do_login(self, parsed):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > web_auth.MAX_FORM_BYTES:
            self._send(400, "请求格式错误", "text/plain; charset=utf-8")
            return

        body = self.rfile.read(length).decode("utf-8", "replace")
        form = parse_qs(body, keep_blank_values=True)

        def field(name):
            values = form.get(name) or [""]
            return values[0]

        username = field("username")
        password = field("password")
        answer = field("captcha")
        next_path = web_auth.safe_next(field("next"))
        client_ip = self.client_address[0]

        error = ""
        if not self.config.captcha.verify(field("captcha_token"), answer):
            error = "验证码错误或已过期，请重新输入"
        elif not self.config.auth.verify_credentials(username, password):
            error = "用户名或密码错误"

        if error:
            log("登录失败: 用户 %s (%s, 原因: %s)" % (username or "-", client_ip, error))
            time.sleep(0.3)  # 轻微延迟，降低自动化爆破速度
            token, _code = self.config.captcha.new()
            self._send(401, web_auth.render_login_page(next_path, token, error),
                       "text/html; charset=utf-8", {"Cache-Control": "no-store"})
            return

        session = self.config.auth.issue_session()
        log("登录成功: 用户 %s (%s)" % (username, client_ip))
        self._redirect(next_path, web_auth.session_cookie(
            session, self.config.auth.session_max_age()))

    def _deny_unauthenticated(self, parsed):
        if self.config.log_rejects:
            log("拒绝 %s %s (原因: %s)" % (
                self.command, self.path,
                "未初始化" if self.config.auth.needs_setup else "未登录"))
        if self.command in ("GET", "HEAD"):
            entry = "/setup" if self.config.auth.needs_setup else "/login"
            target = "%s%s?next=%s" % (
                web_auth.AUTH_PREFIX, entry, quote(self.path, safe="/"))
            self._redirect(target)
        else:
            self._send(401, b"", "text/plain; charset=utf-8",
                       {"Cache-Control": "no-store"})

    def _forward(self):
        """把请求转发给上游 http-server，并回传响应。"""
        import http.client

        length = self.headers.get("Content-Length")
        body = None
        if length:
            try:
                body = self.rfile.read(int(length))
            except (ValueError, OSError):
                body = None

        # 组装转发请求头：剥离逐跳首部，保留 Range / If-None-Match 等
        fwd_headers = {}
        for key, value in self.headers.items():
            if key.lower() in HOP_BY_HOP or key.lower() == "host":
                continue
            fwd_headers[key] = value

        # 原始路径（含 query）原样转发
        raw_path = self.path
        conn = http.client.HTTPConnection(
            self.config.upstream_host, self.config.upstream_port, timeout=60)
        try:
            conn.request(self.command, raw_path, body=body, headers=fwd_headers)
            resp = conn.getresponse()

            self.send_response(resp.status)
            for key, value in resp.getheaders():
                if key.lower() in HOP_BY_HOP:
                    continue
                self.send_header(key, value)

            # 若上游未给 Content-Length 且非逐跳传输，则补一个，避免 keep-alive 卡死
            has_len = any(k.lower() == "content-length" for k, _ in resp.getheaders())
            if not has_len and resp.status not in (204, 304):
                payload = resp.read()
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)
                return

            self.end_headers()
            if self.command != "HEAD":
                # 分块透传，避免大文件（onnx 动辄几百 MB）全量驻留内存
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception as exc:  # noqa: BLE001
            log("上游请求失败 %s: %s" % (raw_path, exc))
            try:
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()
            except Exception:  # noqa: BLE001
                pass
        finally:
            conn.close()

    def _handle(self):
        parsed = urlparse(self.path)

        # 认证内部路径（登录页 / 验证码 / 退出）不走门禁校验
        if parsed.path == web_auth.AUTH_PREFIX or \
                parsed.path.startswith(web_auth.AUTH_PREFIX + "/"):
            self._handle_auth(parsed)
            return

        # 根目录隐藏：无论是否登录，访问 "/" 一律 404，不暴露目录列表
        if self.config.is_hidden_root(parsed.path):
            self._reject("root_hidden", self.path)
            return

        if self.config.auth.needs_setup:
            # 尚未初始化：除免校验路径 / token 外，一律引导到初始化页
            if (self.config.is_allowed_path(parsed.path)
                    or self.config.token_ok(parsed.path, parsed.query)):
                self._forward()
            else:
                self._deny_unauthenticated(parsed)
            return

        if self.config.auth_enabled:
            # 免校验路径 / 已登录会话 / 旧 token 任一满足即放行
            if (self.config.is_allowed_path(parsed.path)
                    or self._session_ok()
                    or self.config.token_ok(parsed.path, parsed.query)):
                self._forward()
            else:
                self._deny_unauthenticated(parsed)
            return

        allowed, reason = self.config.check(parsed.path, parsed.query)
        if not allowed:
            self._reject(reason, self.path)
            return
        self._forward()

    do_GET = _handle
    do_HEAD = _handle
    do_POST = _handle
    do_PUT = _handle
    do_DELETE = _handle
    do_OPTIONS = _handle


def serve(config=None):
    """启动门禁服务（阻塞）。"""
    config = config or GateConfig()
    GateHandler.config = config

    if config.auth.config_error:
        log("WARN %s" % config.auth.config_error)

    if config.auth.needs_setup:
        log("配置: 尚未初始化管理员账号，首次访问将进入初始化页（配置文件 %s）" % (
            config.auth.config_path))
    elif config.auth_enabled:
        log("配置: 登录认证已启用（用户 %s，验证码 %d 位，会话 %d 小时）" % (
            config.auth.username, web_auth.CAPTCHA_LENGTH,
            config.auth.session_hours))
        if config.param:
            log("附加: 仍接受 ?%s 参数直接访问（供下游程序免登录调用）" % config.param)
    elif not config.param:
        if config.hide_root:
            log("配置: 纯反向代理模式（未配置登录/token），仅隐藏根目录")
        else:
            log("警告: 未配置登录认证或 GATE_PARAM，门禁将放行所有请求")
    elif not config.value:
        log("配置: 校验参数 ?%s 是否存在（不校验具体值）" % config.param)
    else:
        log("配置: 校验参数 ?%s=%s" % (config.param, config.value))

    if config.allow_paths:
        log("免校验路径: %s" % ", ".join(config.allow_paths))
    if config.hide_root:
        log("根目录隐藏: 访问 / 将返回 404")
    log("监听 %s:%d -> 上游 %s:%d" % (
        config.listen_host, config.listen_port,
        config.upstream_host, config.upstream_port))

    httpd = ThreadingHTTPServer((config.listen_host, config.listen_port), GateHandler)
    httpd.daemon_threads = True
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("门禁收到中断，退出")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(serve())
