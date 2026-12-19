#!/usr/bin/env python3
"""逐个检查插件前端：对 plugins/*/web-src/tsconfig.json 执行 vue-tsc --noEmit。

用法（工作目录任意）：
    python tools/typecheck_plugins.py

退出码：0 表示全部通过或没有插件前端；1 表示存在类型错误或找不到 vue-tsc。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

# Windows 管道（CI/IDE 捕获）默认按系统 ANSI 编码输出，中文提示会变乱码；
# 统一强制 UTF-8，与 Node 侧工具和大多数终端的解码方式一致。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
VUE_TSC = WEB_DIR / "node_modules" / "vue-tsc" / "bin" / "vue-tsc.js"


def main() -> int:
    if not VUE_TSC.is_file():
        print(f"[typecheck] 找不到 vue-tsc：{VUE_TSC}", file=sys.stderr)
        return 1

    plugins_dir = ROOT / "plugins"
    tsconfigs = sorted(plugins_dir.glob("*/web-src/tsconfig.json")) if plugins_dir.is_dir() else []
    if not tsconfigs:
        print("[typecheck] 未发现插件前端 tsconfig（plugins/*/web-src/tsconfig.json），跳过检查")
        return 0

    failures: list[str] = []
    for tsconfig in tsconfigs:
        plugin_id = tsconfig.parent.parent.name
        print(f"[typecheck] {plugin_id}: {tsconfig.relative_to(ROOT)}")
        cmd = ["node", str(VUE_TSC), "-p", str(tsconfig.resolve()), "--noEmit"]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(WEB_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            print(f"[typecheck] {plugin_id} 无法运行 vue-tsc：{exc}", file=sys.stderr)
            failures.append(plugin_id)
            continue

        if proc.stdout:
            print(proc.stdout, end="" if proc.stdout.endswith("\n") else "\n")
        if proc.stderr:
            print(proc.stderr, end="" if proc.stderr.endswith("\n") else "\n", file=sys.stderr)

        if proc.returncode != 0:
            print(f"[typecheck] {plugin_id} 失败（exit {proc.returncode}）", file=sys.stderr)
            failures.append(plugin_id)
        else:
            print(f"[typecheck] {plugin_id} 通过")

    if failures:
        print(f"[typecheck] 失败 {len(failures)} 个：{', '.join(failures)}", file=sys.stderr)
        return 1

    print(f"[typecheck] 全部通过（{len(tsconfigs)} 个插件）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
