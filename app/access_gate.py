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
  - 仅依赖标准库，无需在 Alpine 3.8 上额外装包
  - 透传上游全部响应头与状态码，不破坏 http-server 的 ETag / 304 / Range 语义
  - 透传请求方法、请求体、Content-Type，支持 POST 下载场景
"""

from __future__ import print_function

import os
import socketserver
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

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
        # 上游 http-server 地址
        self.upstream_host = env.get("GATE_UPSTREAM_HOST", "127.0.0.1").strip()
        self.upstream_port = int(env.get("GATE_UPSTREAM_PORT", "8081"))
        # 门禁自身监听
        self.listen_host = env.get("GATE_LISTEN_HOST", "0.0.0.0").strip()
        self.listen_port = int(env.get("GATE_LISTEN_PORT", "8080"))
        # 日志是否记录每次被拦截的请求
        self.log_rejects = env.get("GATE_LOG_REJECTS", "1").strip().lower() in ("1", "true", "yes")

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


class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    """多线程 HTTP 服务器。

    兼容写法：标准库的 http.server.ThreadingHTTPServer 是 Python 3.7+ 才有的，
    而本镜像内为 Alpine 3.8 自带的 Python 3.6.9，故用 MixIn 自行组合。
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

    if not config.param:
        log("警告: 未配置 GATE_PARAM，门禁将放行所有请求")
    elif not config.value:
        log("配置: 校验参数 ?%s 是否存在（不校验具体值）" % config.param)
    else:
        log("配置: 校验参数 ?%s=%s" % (config.param, config.value))

    if config.allow_paths:
        log("免校验路径: %s" % ", ".join(config.allow_paths))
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
