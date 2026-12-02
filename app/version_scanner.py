#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模型目录版本扫描器。

在根目录下递归查找每个同时包含「模型文件」(默认 best.onnx) 与「yaml 配置」的目录，
为每个目录原子地生成 version.json，记录模型与配置的文件信息、MD5 指纹与生成时间。

用法:
    python3 version_scanner.py --root /public
    python3 version_scanner.py --root "D:\\数据集\\★模型" --dry-run
"""

from __future__ import print_function

import argparse
import fnmatch
import hashlib
import json
import os
import sys
import tempfile
import time
from datetime import datetime

CHUNK_SIZE = 4096
DEFAULT_MODEL_NAME = "best.onnx"
DEFAULT_OUTPUT_NAME = "version.json"
CONFIG_EXTENSIONS = (".yaml", ".yml")
# 多个 yaml 同名存在时的优先顺序，保证多次运行结果稳定
PREFERRED_CONFIG_NAMES = ("args.yaml", "config.yaml", "default.yaml", "data.yaml", "hyp.yaml")
DEFAULT_EXCLUDES = (
    ".git", ".svn", ".hg", "node_modules", "__pycache__",
    ".idea", ".vscode", ".workbuddy", ".cache", "tmp",
)


def log(message):
    """统一日志输出（带时间戳，容器内直接进 docker logs）。"""
    sys.stdout.write("[%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), message))
    sys.stdout.flush()


def file_md5(path):
    """计算文件 MD5（分块读取，避免大模型文件占满内存）。"""
    md5 = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b""):
            md5.update(chunk)
    return md5.hexdigest()


def get_file_info(path):
    """生成单个文件的元信息。"""
    return {
        "file_name": os.path.basename(path),
        "file_size_kb": round(os.path.getsize(path) / 1024, 2),
        "last_modified": datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M:%S"),
        "md5": file_md5(path),
    }


def _pick_config(names):
    """从候选 yaml 文件名中确定性地挑一个（优先常见配置名，其次按字典序）。"""
    lookup = dict((name.lower(), name) for name in names)
    for preferred in PREFERRED_CONFIG_NAMES:
        if preferred in lookup:
            return lookup[preferred]
    for name in sorted(names):
        if name.lower().endswith(CONFIG_EXTENSIONS):
            return name
    return None


def find_files_in_folder(folder, model_name=DEFAULT_MODEL_NAME):
    """在单个目录内寻找模型文件与 yaml 配置文件。

    模型文件只认 model_name（默认 best.onnx）；yaml 优先取 args.yaml/config.yaml 等常见名。
    """
    model_file = None
    config_names = []
    try:
        entries = os.listdir(folder)
    except OSError as exc:
        log("WARN 无法读取目录 %s: %s" % (folder, exc))
        return None, None

    for name in entries:
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        lower = name.lower()
        if lower == model_name.lower():
            model_file = path
        elif lower.endswith(CONFIG_EXTENSIONS):
            config_names.append(name)

    config_file = None
    chosen = _pick_config(config_names)
    if chosen:
        config_file = os.path.join(folder, chosen)
    return model_file, config_file


def read_previous(path):
    """读取上一次的 version.json，用于判断模型/配置是否发生变化。"""
    try:
        with open(path, "r") as fh:
            return json.load(fh)
    except (IOError, OSError):
        return None
    except ValueError:
        return None


def build_version_data(folder, model_path, config_path, previous=None):
    """组装 version.json 内容（保留原始字段，并追加变更标记与版本指纹）。"""
    data = {
        "folder_name": os.path.basename(os.path.normpath(folder)),
        "model": get_file_info(model_path),
        "config": get_file_info(config_path),
        "version_generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    if previous:
        model_changed = previous.get("model", {}).get("md5") != data["model"]["md5"]
        config_changed = previous.get("config", {}).get("md5") != data["config"]["md5"]
        data["changed"] = bool(model_changed or config_changed)
        if previous.get("version_generated_at"):
            data["previous_version_generated_at"] = previous["version_generated_at"]
    else:
        data["changed"] = True

    fingerprint = hashlib.md5(
        ("%s|%s|%s" % (data["folder_name"], data["model"]["md5"], data["config"]["md5"])).encode("utf-8")
    ).hexdigest()[:12]
    data["version"] = fingerprint
    return data


def write_json_atomic(path, data):
    """原子写文件：先写临时文件再 rename，避免 http-server 读到半截 JSON。"""
    directory = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".version-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=4, ensure_ascii=False)
            fh.write("\n")
        try:
            os.replace(tmp_path, path)
        except AttributeError:  # Python 3.2 兜底
            os.rename(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _is_excluded(name, excludes):
    for pattern in excludes:
        if fnmatch.fnmatch(name, pattern):
            return True
    return False


def scan_tree(root, model_name=DEFAULT_MODEL_NAME, output_name=DEFAULT_OUTPUT_NAME,
              excludes=DEFAULT_EXCLUDES, dry_run=False):
    """递归扫描根目录，为每个命中目录生成 version.json。

    返回结果列表，每项包含目录、输出路径与是否发生变化。
    """
    results = []
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        raise RuntimeError("根目录不存在或不是目录: %s" % root)

    for dirpath, dirnames, _filenames in os.walk(root, topdown=True, followlinks=False):
        # 原地裁剪 dirnames，实现目录级排除
        dirnames[:] = sorted(name for name in dirnames if not _is_excluded(name, excludes))

        model_path, config_path = find_files_in_folder(dirpath, model_name)
        if not model_path or not config_path:
            continue

        out_path = os.path.join(dirpath, output_name)
        previous = read_previous(out_path)
        try:
            data = build_version_data(dirpath, model_path, config_path, previous)
        except (IOError, OSError) as exc:
            log("ERROR 处理目录失败 %s: %s" % (dirpath, exc))
            continue

        if not dry_run:
            try:
                write_json_atomic(out_path, data)
            except (IOError, OSError) as exc:
                log("ERROR 写入失败 %s: %s" % (out_path, exc))
                continue

        results.append({
            "folder": dirpath,
            "output": out_path,
            "changed": data["changed"],
            "version": data["version"],
        })
    return results


def _env_list(name, default):
    raw = os.environ.get(name)
    if not raw:
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="为每个包含 best.onnx 与 yaml 配置的模型目录生成 version.json")
    parser.add_argument("--root", default=os.environ.get("SCAN_ROOT", "/public"),
                        help="扫描根目录（默认取环境变量 SCAN_ROOT 或 /public）")
    parser.add_argument("--model-name", default=os.environ.get("MODEL_NAME", DEFAULT_MODEL_NAME),
                        help="模型文件名（默认 best.onnx）")
    parser.add_argument("--output-name", default=os.environ.get("OUTPUT_NAME", DEFAULT_OUTPUT_NAME),
                        help="输出文件名（默认 version.json）")
    parser.add_argument("--exclude", action="append", default=None,
                        help="需要排除的目录名（可重复指定）")
    parser.add_argument("--dry-run", action="store_true", help="只报告不写文件")
    args = parser.parse_args(argv)

    excludes = tuple(args.exclude) if args.exclude else tuple(
        _env_list("SCAN_EXCLUDE", DEFAULT_EXCLUDES))

    log("开始扫描: root=%s model=%s dry_run=%s" % (args.root, args.model_name, args.dry_run))
    started = time.time()
    try:
        results = scan_tree(
            args.root,
            model_name=args.model_name,
            output_name=args.output_name,
            excludes=excludes,
            dry_run=args.dry_run,
        )
    except RuntimeError as exc:
        log("ERROR %s" % exc)
        return 2

    changed = [item for item in results if item["changed"]]
    for item in results:
        log("%s %s -> %s (version=%s)" % (
            "变更" if item["changed"] else "未变",
            item["folder"], os.path.basename(item["output"]), item["version"]))

    log("扫描完成: 命中 %d 个模型目录, 其中 %d 个有变化, 耗时 %.2fs" % (
        len(results), len(changed), time.time() - started))
    return 0


if __name__ == "__main__":
    sys.exit(main())
