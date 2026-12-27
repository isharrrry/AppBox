#!/usr/bin/env python3
r"""构建 apphub 发布件：官方插件包 + 前端 + wheel + Windows/Linux 发行包。

用法（在 40-build/10-apphub/ 下）：
    ..\..\.venv\Scripts\python.exe tools/build_release.py
    ..\..\.venv\Scripts\python.exe tools/build_release.py --skip-plugins

产物：
- packages/<id>@<version>/ 与 packages/<id>-<version>.zip
- src/apphub/web/dist/（随 wheel 分发）
- dist/apphub_core-<version>-py3-none-any.whl
- dist/plugins/<id>-<version>.zip（官方插件发布包副本）
- dist/apphub-<version>-windows.zip（Windows 发行包：wheel + 插件 + install.bat/start.bat）
- dist/apphub-<version>-linux.tar.gz（Linux 发行包：wheel + 插件 + install.sh/start.sh）
- dist/SHA256SUMS.txt（上述发布件的 SHA-256 清单）
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
import zipfile
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]

_WINDOWS_INSTALL_BAT = """@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo [apphub] 未找到 Python 3.11+，请先安装并加入 PATH。
  exit /b 1
)

if not exist ".venv\\Scripts\\python.exe" (
  echo [apphub] 创建虚拟环境 .venv ...
  %PY% -m venv .venv
  if errorlevel 1 exit /b 1
)

".venv\\Scripts\\python.exe" -m pip install "__WHEEL__"
if errorlevel 1 exit /b 1
".venv\\Scripts\\apphub.exe" init --home hub --profile standard --packages-dir plugins
if errorlevel 1 exit /b 1

echo.
echo [apphub] 安装完成。双击 start.bat 启动（桌面窗口模式）。
endlocal
"""

_WINDOWS_START_BAT = """@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\\Scripts\\apphub.exe" (
  echo [apphub] 尚未安装，请先运行 install.bat。
  pause
  exit /b 1
)
".venv\\Scripts\\apphub.exe" --home hub serve --mode window %*
endlocal
"""

_LINUX_INSTALL_SH = """#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "[apphub] 未找到 Python 3.11+，请先安装 python3。" >&2
  exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
  if ! "$PY" -m venv .venv; then
    echo "[apphub] 创建虚拟环境失败；Debian/Ubuntu 请先安装 python3-venv。" >&2
    exit 1
  fi
fi

".venv/bin/python" -m pip install "__WHEEL__"
".venv/bin/apphub" init --home hub --profile standard --packages-dir plugins

echo
echo "[apphub] 安装完成。运行 ./start.sh 启动（默认浏览器模式；桌面窗口：./start.sh --mode window）。"
"""

_LINUX_START_SH = """#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"
if [ ! -x ".venv/bin/apphub" ]; then
  echo "[apphub] 尚未安装，请先运行 ./install.sh。" >&2
  exit 1
fi
exec ".venv/bin/apphub" --home hub serve "$@"
"""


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


def _project_version() -> str:
    try:
        data = tomllib.loads((APP_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return "0.0.0"
    return str((data.get("project") or {}).get("version") or "0.0.0")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _bundle_readmes(platform: str, version: str, wheel_name: str) -> list[tuple[str, bytes, int]]:
    if platform == "windows":
        label = "Windows"
        python_req = "Python 3.11+（安装时勾选 Add python.exe to PATH）"
        python_req_en = "Python 3.11+ on PATH"
        install_cmd, start_cmd = "install.bat", "start.bat"
        browser_cmd, window_cmd = "start.bat --mode browser", "start.bat"
    else:
        label = "Linux"
        python_req = "Python 3.11+（Debian/Ubuntu 另需安装 python3-venv）"
        python_req_en = "Python 3.11+ (install python3-venv on Debian/Ubuntu)"
        install_cmd, start_cmd = "./install.sh", "./start.sh"
        browser_cmd, window_cmd = "./start.sh", "./start.sh --mode window"
    zh = f"""# apphub {version} · {label} 发行包

本包包含主程序 wheel（`{wheel_name}`）、六个官方插件 zip（`plugins/`）与安装/启动脚本。

## 环境要求

- {python_req}
- 首次安装需要访问 PyPI（或已配置 pip 国内镜像）

## 安装与启动

1. 解压本发行包到任意目录。
2. 执行 `{install_cmd}`：创建 `.venv`、安装主程序、初始化 `hub/`（profile=standard）并安装官方插件。
3. 执行 `{start_cmd}` 启动（默认地址 `http://127.0.0.1:5100/`）；浏览器模式：`{browser_cmd}`，桌面窗口模式：`{window_cmd}`。

`SHA256SUMS.txt` 记录本包内 wheel 与插件包的 SHA-256。
"""
    en = f"""# apphub {version} · {label} package

This archive contains the main wheel (`{wheel_name}`), six official plugin zips (`plugins/`) and install/start scripts.

## Requirements

- {python_req_en}
- Access to PyPI for the first install (or a configured pip mirror)

## Install and run

1. Extract this archive to any directory.
2. Run `{install_cmd}`: creates `.venv`, installs the main package, initializes `hub/` (profile=standard) and installs the official plugins.
3. Run `{start_cmd}` to start the console (default URL `http://127.0.0.1:5100/`). Browser mode: `{browser_cmd}`; desktop window mode: `{window_cmd}`.

`SHA256SUMS.txt` contains SHA-256 checksums of the wheel and plugin zips.
"""
    return [("README.md", zh.encode("utf-8"), 0o644), ("README.en.md", en.encode("utf-8"), 0o644)]


def _write_zip(path: Path, top: str, entries: list[tuple[str, bytes, int]]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data, _mode in entries:
            info = zipfile.ZipInfo(f"{top}/{name}")
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)


def _write_tar_gz(path: Path, top: str, entries: list[tuple[str, bytes, int]]) -> None:
    now = int(time.time())
    with tarfile.open(path, "w:gz") as archive:
        dirs: set[str] = set()
        for name, data, mode in entries:
            parent_part = Path(name).parent.as_posix()
            if parent_part != ".":
                parent = f"{top}/{parent_part}"
                if parent not in dirs:
                    info = tarfile.TarInfo(parent)
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    info.mtime = now
                    archive.addfile(info)
                    dirs.add(parent)
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            info.mode = mode
            info.mtime = now
            archive.addfile(info, io.BytesIO(data))


def _build_platform_bundles(
    dist_dir: Path,
    *,
    version: str,
    wheel: Path,
    plugin_zips: list[Path],
) -> dict[str, str]:
    """生成 Windows zip 与 Linux tar.gz 发行包；两者共用同一轮 wheel/插件，只是脚本与格式不同。"""
    wheel_bytes = wheel.read_bytes()
    plugin_bytes = [(item.name, item.read_bytes()) for item in plugin_zips]
    checksum_entries = [(wheel.name, wheel_bytes), *[(f"plugins/{name}", data) for name, data in plugin_bytes]]
    checksum_lines = sorted(
        f"{_sha256_bytes(data)}  {name}" for name, data in checksum_entries if name.endswith((".whl", ".zip"))
    )
    checksums = ("\n".join(checksum_lines) + "\n").encode("utf-8")
    common: list[tuple[str, bytes, int]] = [
        (wheel.name, wheel_bytes, 0o644),
        *[(f"plugins/{name}", data, 0o644) for name, data in plugin_bytes],
        ("SHA256SUMS.txt", checksums, 0o644),
    ]
    win_scripts = [
        (
            "install.bat",
            _WINDOWS_INSTALL_BAT.replace("__WHEEL__", wheel.name).replace("\n", "\r\n").encode("utf-8"),
            0o644,
        ),
        ("start.bat", _WINDOWS_START_BAT.replace("\n", "\r\n").encode("utf-8"), 0o644),
    ]
    linux_scripts = [
        ("install.sh", _LINUX_INSTALL_SH.replace("__WHEEL__", wheel.name).encode("utf-8"), 0o755),
        ("start.sh", _LINUX_START_SH.encode("utf-8"), 0o755),
    ]
    win_zip = dist_dir / f"apphub-{version}-windows.zip"
    linux_tgz = dist_dir / f"apphub-{version}-linux.tar.gz"
    _write_zip(
        win_zip,
        f"apphub-{version}-windows",
        [*win_scripts, *_bundle_readmes("windows", version, wheel.name), *common],
    )
    _write_tar_gz(
        linux_tgz,
        f"apphub-{version}-linux",
        [*linux_scripts, *_bundle_readmes("linux", version, wheel.name), *common],
    )
    return {"windows": str(win_zip), "linux": str(linux_tgz)}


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
        source_zips = sorted(packages_dir.glob("apphub-*.zip"))
        if source_zips:
            plugin_copy.mkdir(parents=True, exist_ok=True)
            wanted = {item.name for item in source_zips}
            # 清掉上一次构建留下的旧版本插件 zip，避免被打进发行包。
            for stale in plugin_copy.glob("apphub-*.zip"):
                if stale.name not in wanted:
                    stale.unlink()
            for item in source_zips:
                shutil.copy2(item, plugin_copy / item.name)
                copied.append(item.name)

    wheels = sorted(dist_dir.glob("*.whl"), key=lambda p: p.stat().st_mtime, reverse=True)
    version = _project_version()
    plugin_paths = sorted(plugin_copy.glob("apphub-*.zip")) if plugin_copy.is_dir() else []
    bundles: dict[str, str] = {}
    checksum_file = ""
    if wheels:
        bundles = _build_platform_bundles(dist_dir, version=version, wheel=wheels[0], plugin_zips=plugin_paths)
        release_files = [wheels[0], *plugin_paths, *(Path(value) for value in bundles.values())]
        checksum_lines = sorted(f"{_sha256_file(path)}  {path.name}" for path in release_files)
        checksum_path = dist_dir / "SHA256SUMS.txt"
        checksum_path.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
        checksum_file = str(checksum_path)

    payload = {
        "ok": True,
        "app_root": str(APP_ROOT),
        "dist": str(dist_dir),
        "version": version,
        "wheel": str(wheels[0]) if wheels else "",
        "plugin_zips": copied,
        "bundles": bundles,
        "checksums": checksum_file,
        "web_dist": str(APP_ROOT / "src" / "apphub" / "web" / "dist"),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if wheels else 1


if __name__ == "__main__":
    raise SystemExit(main())
