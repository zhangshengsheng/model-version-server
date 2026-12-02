#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""扫描器自测：构造临时模型目录树，校验 version.json 产出是否符合预期。

用法:
    python3 tests/test_version_scanner.py
"""

from __future__ import print_function

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import version_scanner  # noqa: E402

PASSED = []
FAILED = []


def check(condition, message):
    if condition:
        PASSED.append(message)
        print("  PASS  %s" % message)
    else:
        FAILED.append(message)
        print("  FAIL  %s" % message)


def make_model(folder, onnx_bytes=b"fake-onnx-model", yaml_name="args.yaml",
               yaml_bytes=b"nc: 1\n"):
    os.makedirs(folder)
    with open(os.path.join(folder, "best.onnx"), "wb") as fh:
        fh.write(onnx_bytes)
    with open(os.path.join(folder, yaml_name), "wb") as fh:
        fh.write(yaml_bytes)
    return folder


def main():
    root = tempfile.mkdtemp(prefix="mvs_test_")
    print("测试根目录: %s" % root)
    try:
        # 用例 1：正常目录（best.onnx + args.yaml）
        model_a = make_model(os.path.join(root, "modelA"))
        # 用例 2：嵌套子目录
        model_b = make_model(os.path.join(root, "nested", "deep", "modelB"), yaml_name="config.yaml")
        # 用例 3：缺少 yaml —— 不应生成 version.json
        model_c = os.path.join(root, "modelC")
        os.makedirs(model_c)
        with open(os.path.join(model_c, "best.onnx"), "wb") as fh:
            fh.write(b"no-config")
        # 用例 4：缺少 onnx —— 不应生成 version.json
        model_d = os.path.join(root, "modelD")
        os.makedirs(model_d)
        with open(os.path.join(model_d, "args.yaml"), "wb") as fh:
            fh.write(b"nc: 1\n")
        # 用例 5：多 yaml —— 应确定性优先取 args.yaml
        model_e = make_model(os.path.join(root, "modelE"))
        with open(os.path.join(model_e, "zzz.yaml"), "wb") as fh:
            fh.write(b"nc: 2\n")
        # 用例 6：被排除的目录
        model_f = make_model(os.path.join(root, "node_modules", "modelF"))

        print("\n[1] 首次扫描")
        results = version_scanner.scan_tree(root)
        found = set(item["folder"] for item in results)
        check(model_a in found, "modelA 被识别")
        check(model_b in found, "嵌套 modelB 被识别")
        check(model_c not in found, "缺 yaml 的 modelC 被跳过")
        check(model_d not in found, "缺 onnx 的 modelD 被跳过")
        check(model_e in found, "多 yaml 的 modelE 被识别")
        check(model_f not in found, "node_modules 被排除")
        check(len(results) == 3, "命中数量为 3，实际 %d" % len(results))

        print("\n[2] version.json 内容")
        with open(os.path.join(model_a, "version.json"), "r") as fh:
            data = json.load(fh)
        check(data.get("folder_name") == "modelA", "folder_name == modelA")
        check(data.get("model", {}).get("file_name") == "best.onnx", "model.file_name 正确")
        check(len(data.get("model", {}).get("md5", "")) == 32, "model.md5 为 32 位")
        check(data.get("config", {}).get("file_name") == "args.yaml", "config 为 args.yaml（优先于 zzz.yaml）")
        check(data.get("model", {}).get("file_size_kb", 0) > 0, "file_size_kb 大于 0")
        check("version_generated_at" in data, "含 version_generated_at")
        check(len(data.get("version", "")) == 12, "version 指纹为 12 位")
        check(data.get("changed") is True, "首次生成 changed == True")

        print("\n[3] 二次扫描（内容未变）")
        results2 = version_scanner.scan_tree(root)
        check(all(item["changed"] is False for item in results2), "全部标记为未变更")
        with open(os.path.join(model_a, "version.json"), "r") as fh:
            data2 = json.load(fh)
        check(data2.get("previous_version_generated_at") == data.get("version_generated_at"),
              "保留 previous_version_generated_at")
        check(data2.get("version") == data.get("version"), "version 指纹保持稳定")

        print("\n[4] 模型变更后重扫")
        with open(os.path.join(model_a, "best.onnx"), "wb") as fh:
            fh.write(b"changed-onnx-content")
        results3 = version_scanner.scan_tree(root)
        changed_map = dict((item["folder"], item["changed"]) for item in results3)
        check(changed_map.get(model_a) is True, "modelA 标记为已变更")
        check(changed_map.get(model_b) is False, "modelB 仍为未变更")
        with open(os.path.join(model_a, "version.json"), "r") as fh:
            data3 = json.load(fh)
        check(data3.get("version") != data.get("version"), "变更后 version 指纹改变")

        print("\n[5] dry-run 不写文件")
        model_g = make_model(os.path.join(root, "modelG"))
        version_scanner.scan_tree(root, dry_run=True)
        check(not os.path.exists(os.path.join(model_g, "version.json")), "dry-run 未生成文件")

        print("\n[6] 原子写入无残留临时文件")
        leftovers = [n for n in os.listdir(model_a) if n.startswith(".version-")]
        check(not leftovers, "无 .version-* 临时文件残留")

        print("\n[7] 根目录不存在时抛错")
        try:
            version_scanner.scan_tree(os.path.join(root, "no-such-dir"))
            check(False, "应抛出 RuntimeError")
        except RuntimeError:
            check(True, "根目录不存在时正确抛出 RuntimeError")

        print("\n结果: %d 通过, %d 失败" % (len(PASSED), len(FAILED)))
        if FAILED:
            for item in FAILED:
                print("  FAILED: %s" % item)
            return 1
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
