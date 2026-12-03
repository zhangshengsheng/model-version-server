#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""登录认证与图形验证码（仅标准库，兼容 Python 3.6+）。

职责：
  - 账号密码校验（AUTH_USER / AUTH_PASSWORD）
  - 图形验证码：纯 Python 生成 PNG，无需 Pillow / 字体文件
  - 会话：HMAC 签名的 Cookie，服务端无状态

由 access_gate.py 调用：门禁在转发前要求有效会话，登录页 / 验证码 / 退出
等内部路径统一挂在 /__auth/ 前缀下。
"""

from __future__ import print_function

import base64
import hashlib
import hmac
import html
import json
import os
import random
import struct
import threading
import time
import zlib
from urllib.parse import parse_qs, quote, urlparse  # noqa: F401

COOKIE_NAME = "mvs_session"
AUTH_PREFIX = "/__auth"
DEFAULT_CONFIG_PATH = "/data/auth.json"
PBKDF2_ITERATIONS = 120000
CAPTCHA_CHARSET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # 去掉易混淆的 0/1/I/O
CAPTCHA_LENGTH = 4
CAPTCHA_TTL = 120
MAX_FORM_BYTES = 4096


def _env_int(value, default, minimum, maximum):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _safe_eq(left, right):
    """常量时间字符串比较（先编码，避免非 ASCII 字符报错）。"""
    try:
        return hmac.compare_digest(
            (left or "").encode("utf-8"), (right or "").encode("utf-8"))
    except (TypeError, UnicodeError):
        return False


def _hash_password(password):
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256$%d$%s$%s" % (
        PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"))


def _verify_password(password, stored):
    try:
        algorithm, iterations, salt_b64, hash_b64 = (stored or "").split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        digest = hashlib.pbkdf2_hmac(
            "sha256", (password or "").encode("utf-8"), salt, int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


class AuthConfig(object):
    """认证配置。

    账号来源两种，优先环境变量 AUTH_USER / AUTH_PASSWORD；
    未配置时使用首次初始化写入的配置文件（默认 /data/auth.json，PBKDF2 哈希）。
    """

    def __init__(self, env=None):
        env = os.environ if env is None else env
        self._env_user = env.get("AUTH_USER", "").strip()
        self._env_password = env.get("AUTH_PASSWORD", "").strip()
        self.secret = env.get("AUTH_SECRET", "").strip()
        # AUTH_ENABLED=0 时完全关闭登录验证（退化为纯静态服务）
        self.allow_login = env.get("AUTH_ENABLED", "1").strip().lower() \
            not in ("0", "false", "no", "off")
        self.config_path = env.get("AUTH_CONFIG", DEFAULT_CONFIG_PATH).strip() \
            or DEFAULT_CONFIG_PATH
        self.session_hours = _env_int(env.get("AUTH_SESSION_HOURS"), 12, 1, 24 * 30)
        self.captcha_ttl = _env_int(env.get("AUTH_CAPTCHA_TTL"), CAPTCHA_TTL, 30, 600)
        self._lock = threading.Lock()
        self._file_user = ""
        self._file_hash = ""
        self._load_error = ""
        self._reload_file()

    @property
    def has_env_credentials(self):
        return bool(self._env_user and self._env_password)

    @property
    def username(self):
        return self._env_user if self.has_env_credentials else self._file_user

    @property
    def enabled(self):
        if not self.allow_login:
            return False
        return self.has_env_credentials or bool(self._file_user and self._file_hash)

    @property
    def needs_setup(self):
        """登录已开启但尚未设置任何账号时，需要走首次初始化。"""
        return self.allow_login and not self.enabled

    @property
    def config_error(self):
        return self._load_error

    def _reload_file(self):
        self._file_user = ""
        self._file_hash = ""
        self._load_error = ""
        path = self.config_path
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            user = str(data.get("username") or "").strip()
            password_hash = str(data.get("password_hash") or "").strip()
            if user and password_hash:
                self._file_user = user
                self._file_hash = password_hash
            else:
                self._load_error = "配置文件缺少 username/password_hash"
        except (OSError, ValueError) as exc:
            self._load_error = "读取配置失败: %s" % exc

    def set_credentials(self, username, password):
        """首次初始化：写入账号文件并立即生效。已初始化则返回 False。"""
        username = (username or "").strip()
        with self._lock:
            self._reload_file()
            if self.enabled:
                return False
            password_hash = _hash_password(password)
            payload = {
                "username": username,
                "password_hash": password_hash,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            directory = os.path.dirname(self.config_path)
            if directory and not os.path.isdir(directory):
                try:
                    os.makedirs(directory, exist_ok=True)
                except OSError:
                    pass  # 已存在/无权限时交给下面的写入报错
            temp_path = self.config_path + ".tmp"
            with open(temp_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            try:
                os.chmod(temp_path, 0o600)
            except OSError:
                pass
            os.replace(temp_path, self.config_path)
            self._file_user = username
            self._file_hash = password_hash
            return True

    def verify_credentials(self, username, password):
        if not self.allow_login:
            return False
        if self.has_env_credentials:
            user_ok = _safe_eq(username, self._env_user)
            pass_ok = _safe_eq(password, self._env_password)
            return user_ok and pass_ok
        if not self._file_user or not self._file_hash:
            return False
        if not _safe_eq(username, self._file_user):
            return False
        return _verify_password(password or "", self._file_hash)

    def _key(self):
        if self.secret:
            return self.secret.encode("utf-8")
        # 未配置 AUTH_SECRET 时由账号派生：容器重启后已登录的会话仍然有效
        if self.has_env_credentials:
            material = ("%s\0%s\0model-version-server" % (
                self._env_user, self._env_password)).encode("utf-8")
        else:
            material = ("%s\0%s\0model-version-server" % (
                self._file_user, self._file_hash)).encode("utf-8")
        return hashlib.sha256(material).digest()

    def issue_session(self, now=None):
        expires = int(now if now is not None else time.time()) + self.session_hours * 3600
        payload = str(expires).encode("ascii")
        signature = hmac.new(self._key(), payload, hashlib.sha256).hexdigest()[:32]
        return "%d.%s" % (expires, signature)

    def verify_session(self, token, now=None):
        if not token or "." not in token:
            return False
        expires_text, _, signature = token.partition(".")
        try:
            expires = int(expires_text)
        except ValueError:
            return False
        expected = hmac.new(
            self._key(), expires_text.encode("ascii"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(expected, signature):
            return False
        return expires > int(now if now is not None else time.time())

    def session_max_age(self):
        return self.session_hours * 3600


class CaptchaStore(object):
    """验证码挑战：token -> 文本，一次性、带过期。"""

    def __init__(self, ttl=CAPTCHA_TTL, max_items=2000):
        self.ttl = ttl
        self.max_items = max_items
        self._items = {}
        self._lock = threading.Lock()
        self._rnd = random.SystemRandom()

    def _purge(self, now):
        expired = [key for key, item in self._items.items() if item[1] <= now]
        for key in expired:
            self._items.pop(key, None)

    def new(self):
        """生成一组新验证码，返回 (token, code)。"""
        code = "".join(self._rnd.choice(CAPTCHA_CHARSET) for _ in range(CAPTCHA_LENGTH))
        token = "".join(self._rnd.choice("0123456789abcdef") for _ in range(32))
        now = time.time()
        with self._lock:
            self._purge(now)
            if len(self._items) >= self.max_items:
                self._items.clear()
            self._items[token] = (code, now + self.ttl)
        return token, code

    def get(self, token):
        """按 token 取文本（不过期则返回 None）。"""
        if not token:
            return None
        now = time.time()
        with self._lock:
            item = self._items.get(token)
            if item is None:
                return None
            if item[1] <= now:
                self._items.pop(token, None)
                return None
            return item[0]

    def verify(self, token, answer):
        """校验并消耗验证码（无论对错都只能使用一次）。"""
        if not token:
            return False
        with self._lock:
            item = self._items.pop(token, None)
        if item is None:
            return False
        code, expires = item
        if expires <= time.time():
            return False
        return _safe_eq((answer or "").strip().upper(), code.upper())


def parse_cookies(header):
    cookies = {}
    for part in (header or "").split(";"):
        if "=" not in part:
            continue
        name, _, value = part.partition("=")
        cookies[name.strip()] = value.strip()
    return cookies


def session_cookie(token, max_age):
    return "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax" % (
        COOKIE_NAME, token, max_age)


def clear_cookie():
    return "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax" % COOKIE_NAME


def safe_next(value, default="/"):
    """登录后的跳转目标：只允许站内绝对路径，防止开放重定向。"""
    if not value or not value.startswith("/"):
        return default
    if value.startswith("//") or value.startswith("/\\"):
        return default
    if value == AUTH_PREFIX or value.startswith(AUTH_PREFIX + "/"):
        return default
    return value


# 5x7 点阵字模（'#' 为笔画）。只覆盖验证码字符集，体积很小。
FONT = {
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": (".###.", "#...#", "....#", "..##.", "....#", "#...#", ".###."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": ("..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."),
    "A": (".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "B": ("####.", "#...#", "#...#", "####.", "#...#", "#...#", "####."),
    "C": (".###.", "#...#", "#....", "#....", "#....", "#...#", ".###."),
    "D": ("####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."),
    "E": ("#####", "#....", "#....", "####.", "#....", "#....", "#####"),
    "F": ("#####", "#....", "#....", "####.", "#....", "#....", "#...."),
    "G": (".###.", "#...#", "#....", "#.###", "#...#", "#...#", ".###."),
    "H": ("#...#", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "J": ("..###", "...#.", "...#.", "...#.", "...#.", "#..#.", ".##.."),
    "K": ("#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"),
    "L": ("#....", "#....", "#....", "#....", "#....", "#....", "#####"),
    "M": ("#...#", "##.##", "#.#.#", "#...#", "#...#", "#...#", "#...#"),
    "N": ("#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#", "#...#"),
    "P": ("####.", "#...#", "#...#", "####.", "#....", "#....", "#...."),
    "Q": (".###.", "#...#", "#...#", "#...#", "#.#.#", "#..#.", ".##.#"),
    "R": ("####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"),
    "S": (".###.", "#...#", "#....", ".###.", "....#", "#...#", ".###."),
    "T": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."),
    "U": ("#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "V": ("#...#", "#...#", "#...#", "#...#", "#...#", ".#.#.", "..#.."),
    "W": ("#...#", "#...#", "#...#", "#...#", "#.#.#", "##.##", "#...#"),
    "X": ("#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"),
    "Y": ("#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."),
    "Z": ("#####", "....#", "...#.", "..#..", ".#...", "#....", "#####"),
}


def _set_pixel(buf, width, height, x, y, color):
    if 0 <= x < width and 0 <= y < height:
        index = (y * width + x) * 3
        buf[index] = color[0]
        buf[index + 1] = color[1]
        buf[index + 2] = color[2]


def _draw_line(buf, width, height, x1, y1, x2, y2, color):
    dx = abs(x2 - x1)
    dy = -abs(y2 - y1)
    step_x = 1 if x1 < x2 else -1
    step_y = 1 if y1 < y2 else -1
    err = dx + dy
    while True:
        _set_pixel(buf, width, height, x1, y1, color)
        if x1 == x2 and y1 == y2:
            break
        err2 = 2 * err
        if err2 >= dy:
            err += dy
            x1 += step_x
        if err2 <= dx:
            err += dx
            y1 += step_y


def _draw_char(buf, width, height, ch, x0, y0, scale, color):
    rows = FONT.get(ch)
    if not rows:
        return
    for row_index, pattern in enumerate(rows):
        for col_index, mark in enumerate(pattern):
            if mark != "#":
                continue
            for dy in range(scale):
                for dx in range(scale):
                    _set_pixel(buf, width, height,
                               x0 + col_index * scale + dx,
                               y0 + row_index * scale + dy, color)


def _png_chunk(tag, data):
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def _encode_png(width, height, rgb):
    stride = width * 3
    raw = bytearray()
    for row in range(height):
        raw.append(0)  # 过滤器类型 0（None）
        raw.extend(rgb[row * stride:(row + 1) * stride])
    return (b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + _png_chunk(b"IEND", b""))


def render_captcha(code, rnd=None):
    """把验证码文本画成 PNG：随机位移 + 干扰线/点，返回字节串。"""
    rnd = rnd or random.SystemRandom()
    scale = 4
    gap = 8
    char_width = 5 * scale
    char_height = 7 * scale
    margin_x = 10
    width = margin_x * 2 + len(code) * char_width + (len(code) - 1) * gap
    height = char_height + 16

    background = (rnd.randint(238, 255), rnd.randint(238, 255), rnd.randint(238, 255))
    buf = bytearray()
    for _ in range(width * height):
        buf.extend(background)

    # 浅色干扰线
    for _ in range(3):
        _draw_line(buf, width, height,
                   rnd.randint(0, width - 1), rnd.randint(0, height - 1),
                   rnd.randint(0, width - 1), rnd.randint(0, height - 1),
                   (rnd.randint(150, 210), rnd.randint(150, 210), rnd.randint(150, 210)))

    # 干扰点
    for _ in range(width * height // 60):
        _set_pixel(buf, width, height,
                   rnd.randint(0, width - 1), rnd.randint(0, height - 1),
                   (rnd.randint(140, 215), rnd.randint(140, 215), rnd.randint(140, 215)))

    palette = ((23, 51, 105), (129, 28, 48), (17, 87, 60),
               (94, 56, 12), (74, 25, 101), (12, 74, 106))
    for index, ch in enumerate(code):
        x0 = margin_x + index * (char_width + gap) + rnd.randint(-2, 2)
        y0 = 8 + rnd.randint(-4, 3)
        _draw_char(buf, width, height, ch, max(0, x0), max(0, y0), scale,
                   palette[rnd.randrange(len(palette))])

    return _encode_png(width, height, buf)


_CSS = """
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px;
background:linear-gradient(135deg,#1f2937,#0f172a);
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",Arial,sans-serif}
.card{width:340px;max-width:100%;padding:28px 24px;border-radius:14px;background:#fff;
box-shadow:0 18px 50px rgba(0,0,0,.35)}
h1{margin:0 0 6px;font-size:20px;color:#111827}
.sub{margin:0 0 18px;font-size:13px;color:#6b7280}
label{display:block;margin-bottom:14px;font-size:13px;color:#374151}
input[type=text],input[type=password]{width:100%;margin-top:6px;padding:10px 12px;border:1px solid #d1d5db;
border-radius:8px;font-size:14px;color:#111827;background:#fff;outline:none}
input[type=text]:focus,input[type=password]:focus{border-color:#2563eb;box-shadow:0 0 0 3px rgba(37,99,235,.15)}
.row{display:flex;gap:8px;align-items:center;margin-top:6px}
.row input{flex:1;margin-top:0}
.row img{width:124px;height:44px;min-width:124px;border-radius:6px;border:1px solid #e5e7eb;
cursor:pointer;background:#f9fafb}
.hint{margin:6px 0 0;font-size:12px;color:#9ca3af}
button{width:100%;margin-top:10px;padding:11px;border:0;border-radius:8px;background:#2563eb;
color:#fff;font-size:15px;cursor:pointer}
button:hover{background:#1d4ed8}
.error{margin:0 0 14px;padding:9px 11px;border-radius:8px;background:#fef2f2;color:#b91c1c;font-size:13px}
"""

_CAPTCHA_FIELD = """  <label>验证码
    <span class="row">
      <input type="text" name="captcha" maxlength="%(length)d" autocomplete="off" required>
      <img src="/__auth/captcha?t=%(token)s" alt="验证码" width="124" height="44" title="点击刷新"
           onclick="this.src='/__auth/captcha?t=%(token)s&amp;r='+Date.now()">
    </span>
  </label>"""


def _html_page(title, body):
    return ("<!DOCTYPE html>\n<html lang=\"zh-CN\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            "<title>" + html.escape(title) + "</title>\n<style>" + _CSS + "</style>\n"
            "</head>\n<body>\n" + body + "\n</body>\n</html>\n")


def _error_block(error):
    return ('<p class="error">%s</p>' % html.escape(error)) if error else ""


def render_login_page(next_path, captcha_token, error=""):
    body = ("""<form class="card" method="post" action="/__auth/login">
  <h1>模型版本服务</h1>
  <p class="sub">请登录后访问模型目录</p>
  %(error)s
  <input type="hidden" name="next" value="%(next)s">
  <input type="hidden" name="captcha_token" value="%(token)s">
  <label>用户名<input type="text" name="username" autocomplete="username" required autofocus></label>
  <label>密码<input type="password" name="password" autocomplete="current-password" required></label>
""" + _CAPTCHA_FIELD + """
  <p class="hint">看不清？点击图片刷新</p>
  <button type="submit">登 录</button>
</form>""") % {
        "error": _error_block(error),
        "next": html.escape(safe_next(next_path)),
        "token": html.escape(captcha_token or ""),
        "length": CAPTCHA_LENGTH,
    }
    return _html_page("登录 · 模型版本服务", body)


def render_setup_page(next_path, captcha_token, error="", username=""):
    body = ("""<form class="card" method="post" action="/__auth/setup">
  <h1>初始化管理员账号</h1>
  <p class="sub">首次使用，请设置登录用的用户名和密码</p>
  %(error)s
  <input type="hidden" name="next" value="%(next)s">
  <input type="hidden" name="captcha_token" value="%(token)s">
  <label>用户名<input type="text" name="username" value="%(username)s" minlength="2" maxlength="64"
autocomplete="username" required autofocus></label>
  <label>密码<input type="password" name="password" minlength="8" maxlength="128"
autocomplete="new-password" required></label>
  <label>确认密码<input type="password" name="confirm" minlength="8" maxlength="128"
autocomplete="new-password" required></label>
""" + _CAPTCHA_FIELD + """
  <p class="hint">密码至少 8 位；看不清？点击图片刷新</p>
  <button type="submit">保存并登录</button>
</form>""") % {
        "error": _error_block(error),
        "next": html.escape(safe_next(next_path)),
        "token": html.escape(captcha_token or ""),
        "username": html.escape(username or ""),
        "length": CAPTCHA_LENGTH,
    }
    return _html_page("初始化 · 模型版本服务", body)
