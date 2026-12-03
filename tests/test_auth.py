#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""登录认证 / 验证码自测：不起 HTTP 服务。

用法:
    python3 tests/test_auth.py
"""

from __future__ import print_function

import os
import struct
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import web_auth  # noqa: E402

PASSED = []
FAILED = []
_TMP_DIR = tempfile.mkdtemp(prefix="mvs_auth_test_")


def config_path(name):
    return os.path.join(_TMP_DIR, name)


def check(condition, message):
    if condition:
        PASSED.append(message)
        print("  PASS  %s" % message)
    else:
        FAILED.append(message)
        print("  FAIL  %s" % message)


def make_auth(**overrides):
    env = {
        "AUTH_USER": "admin",
        "AUTH_PASSWORD": "s3cret",
        "AUTH_SECRET": "",
        "AUTH_SESSION_HOURS": "12",
        "AUTH_CAPTCHA_TTL": "120",
        "AUTH_CONFIG": config_path("auth.json"),
    }
    env.update(overrides)
    return web_auth.AuthConfig(env)


def main():
    print("[1] 启用条件与账号校验")
    check(not web_auth.AuthConfig({"AUTH_CONFIG": config_path("none.json")}).enabled,
          "未配置账号时认证关闭")
    check(not make_auth(AUTH_PASSWORD="").enabled, "缺少密码时认证关闭")
    auth = make_auth()
    check(auth.enabled, "用户名+密码齐全时启用")
    check(auth.verify_credentials("admin", "s3cret"), "正确账号密码通过")
    check(not auth.verify_credentials("admin", "wrong"), "错误密码拒绝")
    check(not auth.verify_credentials("root", "s3cret"), "错误用户名拒绝")
    check(not web_auth.AuthConfig({"AUTH_CONFIG": config_path("none.json")})
          .verify_credentials("", ""), "未启用时拒绝任何账号")

    print("\n[2] 会话签名")
    token = auth.issue_session()
    check(auth.verify_session(token), "签发的会话有效")
    check(not auth.verify_session(""), "空会话无效")
    check(not auth.verify_session(token + "x"), "篡改签名无效")
    check(not auth.verify_session("1.deadbeef"), "伪造会话无效")
    expired = auth.issue_session(now=time.time() - 13 * 3600)
    check(not auth.verify_session(expired), "过期会话无效")
    check(auth.verify_session(auth.issue_session(now=1), now=2), "未过期会话有效")
    check(auth.session_max_age() == 12 * 3600, "会话时长取自配置")

    print("\n[3] 验证码存储")
    store = web_auth.CaptchaStore(ttl=120)
    captcha_token, code = store.new()
    check(len(code) == web_auth.CAPTCHA_LENGTH, "验证码长度正确")
    check(all(ch in web_auth.CAPTCHA_CHARSET for ch in code), "验证码字符均在字符集内")
    check(store.get(captcha_token) == code, "按 token 可取出验证码")
    check(not store.verify(captcha_token, "WRONG"), "错误验证码不通过")
    check(not store.verify(captcha_token, code), "验证码一次性（已消耗）")
    captcha_token, code = store.new()
    check(store.verify(captcha_token, code.lower()), "大小写不敏感通过")
    captcha_token, code = store.new()
    check(store.verify(captcha_token, " %s " % code), "忽略首尾空白")
    stale = web_auth.CaptchaStore(ttl=-1)
    stale_token, stale_code = stale.new()
    check(stale.get(stale_token) is None, "过期验证码取不到")
    check(not stale.verify(stale_token, stale_code), "过期验证码不可用")

    print("\n[4] 验证码图片")
    png = web_auth.render_captcha("A2B9")
    check(png.startswith(b"\x89PNG\r\n\x1a\n"), "输出为 PNG")
    check(png.endswith(b"IEND\xaeB`\x82"), "PNG 以 IEND 结尾")
    width, height = struct.unpack(">II", png[16:24])
    check(width == 124 and height == 44, "图片尺寸 124x44（实际 %dx%d）" % (width, height))
    check(len(png) > 200, "图片内容非空")

    print("\n[5] 跳转地址白名单")
    check(web_auth.safe_next("/m1/version.json") == "/m1/version.json", "站内路径允许")
    check(web_auth.safe_next("") == "/", "空值回退到 /")
    check(web_auth.safe_next("http://evil.com") == "/", "绝对 URL 拒绝")
    check(web_auth.safe_next("//evil.com") == "/", "协议相对地址拒绝")
    check(web_auth.safe_next("/__auth/login") == "/", "认证路径不参与跳回")

    print("\n[6] 首次初始化与持久化")
    setup_path = config_path("init/auth.json")
    fresh = web_auth.AuthConfig({"AUTH_CONFIG": setup_path})
    check(fresh.needs_setup and not fresh.enabled, "无配置文件时为待初始化")
    check(fresh.set_credentials("owner", "Passw0rd!") is True, "初始化写入成功")
    check(fresh.enabled and not fresh.needs_setup, "初始化后启用")
    check(fresh.verify_credentials("owner", "Passw0rd!"), "新账号可登录")
    check(not fresh.verify_credentials("owner", "wrong"), "错误密码拒绝")
    check(os.path.isfile(setup_path), "配置文件已落盘")
    with open(setup_path, "r", encoding="utf-8") as handle:
        raw = handle.read()
    check("Passw0rd!" not in raw, "配置文件不存明文密码")
    reloaded = web_auth.AuthConfig({"AUTH_CONFIG": setup_path})
    check(reloaded.verify_credentials("owner", "Passw0rd!"), "重启后账号仍有效")
    check(reloaded.verify_session(fresh.issue_session()), "重启后会话仍有效")
    check(fresh.set_credentials("other", "Another!1") is False, "已初始化不可重复初始化")
    env_auth = web_auth.AuthConfig({
        "AUTH_USER": "envuser", "AUTH_PASSWORD": "envpass",
        "AUTH_CONFIG": setup_path,
    })
    check(env_auth.verify_credentials("envuser", "envpass"), "环境变量账号优先")
    check(not env_auth.verify_credentials("owner", "Passw0rd!"),
          "环境变量优先时忽略配置文件账号")
    page = web_auth.render_setup_page("/", "0123456789abcdef")
    check("初始化管理员账号" in page and 'name="confirm"' in page, "初始化页含密码确认框")

    print("\n[7] 关闭登录验证")
    off = web_auth.AuthConfig({
        "AUTH_ENABLED": "0",
        "AUTH_USER": "envuser",
        "AUTH_PASSWORD": "envpass",
        "AUTH_CONFIG": setup_path,
    })
    check(not off.allow_login, "AUTH_ENABLED=0 时 allow_login 为 False")
    check(not off.enabled and not off.needs_setup, "环境变量与配置文件账号均被忽略")
    check(not off.verify_credentials("envuser", "envpass"), "关闭后不再校验账号")
    check(not web_auth.AuthConfig({
        "AUTH_ENABLED": "false",
        "AUTH_CONFIG": config_path("none.json"),
    }).needs_setup, "false 等写法同样关闭")

    print("\n结果: %d 通过, %d 失败" % (len(PASSED), len(FAILED)))
    if FAILED:
        for item in FAILED:
            print("  FAILED: %s" % item)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
