#!/usr/bin/env python3
r"""构建 apphub 发布件：官方插件包 + 前端 + wheel。

用法（在 40-build/10-apphub/ 下）：
    ..\..\.venv\Scripts\python.exe tools/build_release.py
    ..\..\.venv\Scripts\python.exe tools/build_release.py --skip-plugins

产物：
- packages/<id>@<version>/ 与 packages/<id>-<version>.zip
- src/apphub/web/dist/（随 wheel 分发）
- dist/apphub_core-<version>-py3-none-any.whl
- dist/plugins/<id>-<version>.zip（官方插件发布包副本）
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]


def _run(cmd: list[str], *, cwd: Path) -> None:
    print(f"[build-release] $ {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=str(cwd))
    if result.returncode != 0:
        raise SystemExit(f"命令失败（exit {result.returncode}）：{' '.join(cmd)}")


def _npm_command() -> str:
    if os.name == "nt":
        candidate = shutil.which("npm.cmd") or shutil.which("npm")
    else:
        candidate = shutil.which("npm")
    if not candidate:
        raise SystemExit("找不到 npm；请先安装 Node.js")
    return candidate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 apphub 发布件")
    parser.add_argument("--skip-plugins", action="store_true", help="跳过官方插件构建")
    parser.add_argument("--skip-web", action="store_true", help="跳过前端构建")
    parser.add_argument("--out", default="dist", help="wheel 输出目录（相对 app 工程根）")
    args = parser.parse_args(argv)

    dist_dir = (APP_ROOT / args.out).resolve()
    dist_dir.mkdir(parents=True, exist_ok=True)

    if not args.skip_plugins:
        _run(["node", str(APP_ROOT / "tools" / "build_plugins.mjs")], cwd=APP_ROOT)

    if not args.skip_web:
        web_dir = APP_ROOT / "web"
        if not (web_dir / "node_modules").is_dir():
            _run([_npm_command(), "install"], cwd=web_dir)
        _run([_npm_command(), "run", "build"], cwd=web_dir)
    if not (APP_ROOT / "src" / "apphub" / "web" / "dist" / "index.html").is_file():
        raise SystemExit("缺少 src/apphub/web/dist/index.html；请先完成前端构建")

    # wheel 构建：当前 venv 已有 setuptools 时关闭构建隔离，避免离线/镜像不可达时卡在下载构建依赖。
    wheel_cmd = [sys.executable, "-m", "pip", "wheel", ".", "--no-deps", "-w", str(dist_dir)]
    if importlib.util.find_spec("setuptools") is not None and importlib.util.find_spec("wheel") is not None:
        wheel_cmd.append("--no-build-isolation")
    _run(wheel_cmd, cwd=APP_ROOT)

    plugin_copy = dist_dir / "plugins"
    packages_dir = APP_ROOT / "packages"
    copied: list[str] = []
    if packages_dir.is_dir():
        plugin_copy.mkdir(parents=True, exist_ok=True)
        for item in sorted(packages_dir.glob("apphub-*.zip")):
            shutil.copy2(item, plugin_copy / item.name)
            copied.append(item.name)

    wheels = sorted(dist_dir.glob("*.whl"), key=lambda p: p.stat().st_mtime, reverse=True)
    payload = {
        "ok": True,
        "app_root": str(APP_ROOT),
        "dist": str(dist_dir),
        "wheel": str(wheels[0]) if wheels else "",
        "plugin_zips": copied,
        "web_dist": str(APP_ROOT / "src" / "apphub" / "web" / "dist"),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if wheels else 1


if __name__ == "__main__":
    raise SystemExit(main())
