#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁逻辑自测：只测校验规则，不起服务。

用法:
    python3 tests/test_access_gate.py
"""

from __future__ import print_function

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import access_gate  # noqa: E402

PASSED = []
FAILED = []


def check(condition, message):
    if condition:
        PASSED.append(message)
        print("  PASS  %s" % message)
    else:
        FAILED.append(message)
        print("  FAIL  %s" % message)


def make_config(**overrides):
    env = {
        "GATE_PARAM": "token",
        "GATE_VALUE": "secret123",
        "GATE_ALLOW_PATHS": "",
        "GATE_UPSTREAM_HOST": "127.0.0.1",
        "GATE_UPSTREAM_PORT": "8081",
        "GATE_LISTEN_HOST": "0.0.0.0",
        "GATE_LISTEN_PORT": "8080",
        "GATE_LOG_REJECTS": "1",
    }
    env.update(overrides)
    return access_gate.GateConfig(env)


def main():
    print("[1] 校验值匹配")
    cfg = make_config()
    allowed, reason = cfg.check("/", "token=secret123")
    check(allowed and reason == "param_ok", "正确 token 放行")
    allowed, reason = cfg.check("/", "token=wrong")
    check(not allowed and reason == "param_mismatch", "错误 token 拒绝")
    allowed, reason = cfg.check("/", "")
    check(not allowed and reason == "missing_param", "无参数拒绝")
    allowed, reason = cfg.check("/", "other=secret123")
    check(not allowed and reason == "missing_param", "参数名不符拒绝")

    print("\n[2] 混合参数与多次出现")
    allowed, _ = cfg.check("/", "a=1&token=secret123&b=2")
    check(allowed, "参数在中间仍放行")
    allowed, _ = cfg.check("/", "token=bad&token=secret123")
    check(allowed, "多值中含正确值放行")
    allowed, _ = cfg.check("/", "token=")
    check(not allowed, "空值 token 拒绝")

    print("\n[3] 只校验参数存在（GATE_VALUE 为空）")
    cfg2 = make_config(GATE_VALUE="")
    allowed, reason = cfg2.check("/", "token=anything")
    check(allowed and reason == "param_present", "任意值放行")
    allowed, reason = cfg2.check("/", "token=")
    check(allowed, "空值也放行（只要求存在）")
    allowed, reason = cfg2.check("/", "x=1")
    check(not allowed, "无参数仍拒绝")

    print("\n[4] 关闭门禁（GATE_PARAM 为空）")
    cfg3 = make_config(GATE_PARAM="")
    allowed, reason = cfg3.check("/", "")
    check(allowed and reason == "no_param_configured", "未配置参数名则全部放行")

    print("\n[5] 免校验路径")
    cfg4 = make_config(GATE_ALLOW_PATHS="/health,/favicon.ico")
    allowed, reason = cfg4.check("/health", "")
    check(allowed and reason == "allow_path", "/health 放行")
    allowed, reason = cfg4.check("/favicon.ico", "")
    check(allowed, "/favicon.ico 放行")
    allowed, reason = cfg4.check("/health/sub", "")
    check(allowed, "/health/sub 前缀放行")
    allowed, reason = cfg4.check("/healthy", "")
    check(not allowed, "/healthy 不应被误放行")
    allowed, reason = cfg4.check("/m1/best.onnx", "")
    check(not allowed, "普通路径仍需校验")

    print("\n[6] 参数名可自定义")
    cfg5 = make_config(GATE_PARAM="key", GATE_VALUE="v1")
    allowed, _ = cfg5.check("/", "key=v1")
    check(allowed, "自定义参数名 key 生效")
    allowed, _ = cfg5.check("/", "token=v1")
    check(not allowed, "旧参数名不再生效")

    print("\n[7] URL 编码的 token")
    cfg6 = make_config()
    allowed, _ = cfg6.check("/", "token=secret%20123")
    check(not allowed, "编码后的空格值不匹配（预期）")
    allowed, _ = cfg6.check("/", "token=secret%2B123")
    check(not allowed, "编码后的 + 不匹配（预期）")

    print("\n[8] 关闭登录验证")
    cfg_off = access_gate.GateConfig({
        "AUTH_ENABLED": "0",
        "GATE_PARAM": "",
        "GATE_ALLOW_PATHS": "",
        "GATE_UPSTREAM_HOST": "127.0.0.1",
        "GATE_UPSTREAM_PORT": "8081",
        "GATE_LISTEN_HOST": "0.0.0.0",
        "GATE_LISTEN_PORT": "8080",
        "GATE_LOG_REJECTS": "1",
    })
    check(not cfg_off.auth.allow_login, "AUTH_ENABLED=0 时登录关闭")
    check(not cfg_off.enabled, "无 token 时门禁整体不启用（纯静态服务）")

    print("\n[8.5] 仅隐藏根目录时门禁仍启用（纯反向代理模式）")
    cfg_hide_only = make_config(GATE_HIDE_ROOT="1", GATE_PARAM="", GATE_VALUE="")
    check(cfg_hide_only.hide_root, "GATE_HIDE_ROOT=1 开启")
    check(cfg_hide_only.enabled, "仅开 hide_root 门禁也启用")
    allowed, reason = cfg_hide_only.check("/", "")
    check(allowed and reason == "no_param_configured", "无登录/token 时其余路径全部放行")
    check(cfg_hide_only.is_hidden_root("/"), "根路径仍被隐藏")

    print("\n[9] 隐藏根目录（GATE_HIDE_ROOT）")
    cfg7 = make_config(GATE_HIDE_ROOT="1")
    check(cfg7.hide_root, "GATE_HIDE_ROOT=1 开启隐藏")
    check(cfg7.is_hidden_root("/"), "根路径 / 判定为隐藏")
    check(not cfg7.is_hidden_root("/m1"), "模型目录不受影响")
    check(not cfg7.is_hidden_root("/m1/version.json"), "普通路径不受影响")
    allowed, _ = cfg7.check("/", "token=secret123")
    check(allowed, "token 校验逻辑本身不受影响（拦截发生在 _handle 层）")

    cfg8 = make_config(GATE_HIDE_ROOT="")
    check(not cfg8.hide_root and not cfg8.is_hidden_root("/"), "默认不隐藏根目录")
    cfg9 = make_config(GATE_HIDE_ROOT="0")
    check(not cfg9.hide_root, "GATE_HIDE_ROOT=0 不隐藏")
    cfg10 = make_config(GATE_HIDE_ROOT="TRUE")
    check(cfg10.hide_root, "开关值大小写不敏感")

    print("\n结果: %d 通过, %d 失败" % (len(PASSED), len(FAILED)))
    if FAILED:
        for item in FAILED:
            print("  FAILED: %s" % item)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
