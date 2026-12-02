#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日定时调度器 + http-server 守护进程。

职责:
  1. 拉起 http-server（静态文件服务，根目录 = SCAN_ROOT）
  2. 容器启动时立即扫描一次（RUN_ON_START=1），让 version.json 立刻可用
  3. 之后每天在 DAILY_AT 指定时间（容器本地时区 TZ）自动扫描一次
  4. http-server 意外退出时自动拉起；收到 SIGTERM/SIGINT 时优雅退出

所有配置均通过环境变量注入，见 docker-compose.yml。
"""

from __future__ import print_function

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import access_gate  # noqa: E402
import version_scanner  # noqa: E402

# 依次尝试的参数组合，兼容不同版本的 http-server CLI（老版本无 --cors）
HTTP_ARG_CANDIDATES = (
    ("-p", "{port}", "-a", "{bind}", "-c-1", "--cors"),
    ("-p", "{port}", "-a", "{bind}", "-c-1"),
    ("-p", "{port}", "-a", "{bind}"),
    ("-p", "{port}"),
    (),
)

_running = True

# http-server 子进程句柄，供看护线程与主线程共享
_http_state = {"proc": None}


def log(message):
    sys.stdout.write("[%s] [scheduler] %s\n" % (
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"), message))
    sys.stdout.flush()


def env(name, default):
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def env_flag(name, default=True):
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on", "y")


def parse_hhmm(text):
    try:
        hour, minute = text.strip().split(":")
        hour, minute = int(hour), int(minute)
    except (AttributeError, ValueError):
        raise ValueError("时间格式错误: %r，应为 HH:MM" % text)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("时间超出范围: %r" % text)
    return hour, minute


def find_http_server():
    """定位 http-server 可执行文件。"""
    found = shutil.which("http-server")
    if found:
        return found
    for candidate in ("/usr/local/bin/http-server", "/usr/bin/http-server"):
        if os.path.exists(candidate):
            return candidate
    return "http-server"


def start_http_server(root, port, bind):
    """启动 http-server；按候选参数逐个尝试，直到某个组合能稳定运行。"""
    exe = find_http_server()
    last_error = None
    for template in HTTP_ARG_CANDIDATES:
        args = [exe] + [item.format(port=port, bind=bind) for item in template]
        try:
            proc = subprocess.Popen(args, cwd=root, stdout=sys.stdout, stderr=sys.stderr)
        except OSError as exc:
            last_error = exc
            continue

        time.sleep(2)
        if proc.poll() is None:
            log("http-server 已启动: %s (cwd=%s)" % (" ".join(args), root))
            return proc
        last_error = "http-server 退出码 %s" % proc.returncode
        log("WARN http-server 启动失败: %s" % last_error)

    log("ERROR 无法启动 http-server: %s" % last_error)
    return None


def run_scan(root, model_name, output_name, excludes, dry_run=False):
    """执行一次扫描，异常不抛出，保证调度循环继续存活。"""
    log("开始扫描 root=%s" % root)
    started = time.time()
    try:
        results = version_scanner.scan_tree(
            root,
            model_name=model_name,
            output_name=output_name,
            excludes=excludes,
            dry_run=dry_run,
        )
    except Exception as exc:  # noqa: BLE001
        log("ERROR 扫描失败: %s" % exc)
        return []

    changed = [item for item in results if item["changed"]]
    for item in changed:
        log("变更目录: %s (version=%s)" % (item["folder"], item["version"]))
    log("扫描完成: 命中 %d 个模型目录, %d 个有变化, 耗时 %.2fs" % (
        len(results), len(changed), time.time() - started))
    return results


def next_run_at(now, hour, minute):
    """计算下一次执行时刻（今天已过则顺延到明天）。"""
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def sleep_until(target):
    """分片睡眠到目标时刻。

    以 1 秒为粒度轮询：PEP 475 规定信号处理后 time.sleep 会继续睡满剩余时间，
    若粒度太粗，收到 SIGTERM 时主线程会迟迟不醒，导致 docker stop 只能超时强杀。
    每秒重新校准也让容器内时钟被调整时仍能正确唤醒。
    """
    while _running:
        remaining = (target - datetime.now()).total_seconds()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 1))


def sleep_for_minute():
    """可中断地等待约 61 秒（跨过当前分钟）。"""
    deadline = time.time() + 61
    while _running:
        remaining = deadline - time.time()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 1))


def handle_signal(signum, _frame):
    global _running
    _running = False
    log("收到信号 %s，正在退出" % signum)


def supervise_http(root, port, bind, interval=10):
    """看护线程：检测到 http-server 退出就立即重新拉起。

    必须独立于每日调度循环——否则 http-server 挂掉后要等到下次扫描才会被修复，
    服务中断会持续近 24 小时。
    """
    while _running:
        # 分片睡眠，保证 SIGTERM 时看护线程能及时退出
        for _ in range(interval):
            if not _running:
                return
            time.sleep(1)
        if not _running:
            break
        proc = _http_state.get("proc")
        if proc is None:
            continue
        if proc.poll() is None:
            continue
        log("WARN http-server 已退出 (code=%s)，尝试重新拉起" % proc.returncode)
        try:
            new_proc = start_http_server(root, port, bind)
        except Exception as exc:  # noqa: BLE001
            log("ERROR http-server 重启失败: %s" % exc)
            continue
        if new_proc is not None:
            _http_state["proc"] = new_proc


def main():
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    root = os.path.abspath(env("SCAN_ROOT", "/public"))
    port = env("HTTP_PORT", "8080")
    bind = env("HTTP_BIND", "0.0.0.0")
    daily_at = env("DAILY_AT", "03:00")
    run_on_start = env_flag("RUN_ON_START", True)
    model_name = env("MODEL_NAME", version_scanner.DEFAULT_MODEL_NAME)
    output_name = env("OUTPUT_NAME", version_scanner.DEFAULT_OUTPUT_NAME)
    excludes = tuple(
        item.strip() for item in env("SCAN_EXCLUDE", ",".join(version_scanner.DEFAULT_EXCLUDES)).split(",")
        if item.strip()
    )

    try:
        hour, minute = parse_hhmm(daily_at)
    except ValueError as exc:
        log("ERROR %s，使用默认 03:00" % exc)
        hour, minute = 3, 0

    log("配置: root=%s port=%s bind=%s daily_at=%s run_on_start=%s" % (
        root, port, bind, daily_at, run_on_start))

    # 门禁配置：登录认证或 token 任一配置即启用；都没有则退化为纯 http-server
    gate_config = access_gate.GateConfig()
    gate_enabled = gate_config.enabled

    if gate_enabled:
        # http-server 只监听本机高位端口，由门禁统一对外
        upstream_port = gate_config.upstream_port
        upstream_host = gate_config.upstream_host
        http_proc = start_http_server(root, upstream_port, upstream_host)
        _http_state["proc"] = http_proc

        # 门禁线程：对外监听 GATE_LISTEN_PORT
        gate_thread = threading.Thread(
            target=access_gate.serve, args=(gate_config,))
        gate_thread.daemon = True
        gate_thread.start()
        if gate_config.auth_enabled:
            log("门禁已启用: 登录认证 + 验证码，对外端口 %d" % gate_config.listen_port)
        elif gate_config.auth.needs_setup:
            log("门禁已启用: 等待首次初始化管理员账号，对外端口 %d" % gate_config.listen_port)
        else:
            log("门禁已启用: 对外端口 %d，校验 ?%s" % (
                gate_config.listen_port, gate_config.param))
    else:
        # 未配置门禁：直接对外提供 http-server
        http_proc = start_http_server(root, port, bind)
        _http_state["proc"] = http_proc
        log("门禁未启用（AUTH_USER / GATE_PARAM 均为空），直接对外提供静态服务")

    # 看护线程：与每日调度解耦，http-server 挂了 10 秒内自动恢复
    watch_target = (root, gate_config.upstream_port, gate_config.upstream_host) \
        if gate_enabled else (root, port, bind)
    watcher = threading.Thread(target=supervise_http, args=watch_target)
    watcher.daemon = True
    watcher.start()

    if run_on_start:
        run_scan(root, model_name, output_name, excludes)

    while _running:
        target = next_run_at(datetime.now(), hour, minute)
        log("下次执行时间: %s" % target.strftime("%Y-%m-%d %H:%M:%S"))
        sleep_until(target)
        if not _running:
            break
        run_scan(root, model_name, output_name, excludes)
        # 跨过当前分钟，避免同一天重复触发（分片睡眠，保证 SIGTERM 能及时响应）
        sleep_for_minute()

    proc = _http_state.get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            proc.kill()
    log("调度器已退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
