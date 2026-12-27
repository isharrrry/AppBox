#!/usr/bin/env python3
"""发布前验证：检查 wheel 内容、离线安装、CLI 装插件、启动服务与首页。

用法（在 app 工程根）：
    python tools/verify_release.py
    python tools/verify_release.py --wheel dist/apphub_core-0.1.0-py3-none-any.whl
    python tools/verify_release.py --require-bundles

脚本只创建临时目录/临时 venv，结束后自清理；不访问外网（依赖通过 PYTHONPATH 复用当前环境）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
SEARCH_DIRS = (
    APP_ROOT / "dist",
    APP_ROOT / ".tmp" / "wheel-check",
    APP_ROOT.parents[1] / "80-derived" / "wheels",
)

REQUIRED_WHEEL = (
    "apphub/cli.py",
    "apphub/__main__.py",
    "apphub/host/shell_app.py",
    "apphub/plugin_sdk/__init__.py",
    "apphub/application/pluginhost/manifest.py",
    "apphub/adapters/inbound/shell_http/app.py",
    "apphub/resources/services.yaml",
    "apphub/web/dist/index.html",
)
FORBIDDEN_PARTS = (
    "apphub/application/apps/",
    "apphub/application/services/",
    "apphub/application/supervisor/",
    "apphub/application/notes/",
    "apphub/application/telemetry/",
    "apphub/application/repositories/",
    "apphub/application/transfers/",
    "apphub/application/publishing/",
    "apphub/application/deployments/",
    "apphub/adapters/inbound/console_http/",
    "apphub/adapters/outbound/sqlite_catalog/",
    "plugins/",
)
SENSITIVE_PATTERNS = (
    (r"\u7231\u751f", "client-name"),
    (r"BZ\d{7}", "internal-code"),
    (r"\b192\.168\.\d+\.\d+\b", "private-ip"),
    (r"\b110\.42\.\d+\.\d+\b", "test-public-ip"),
    (r"[A-Za-z]:\\\\repo\\\\", "internal-path"),
)


def _find_wheel(explicit: str | None) -> Path:
    if explicit:
        wheel = Path(explicit).expanduser().resolve()
        if not wheel.is_file():
            raise SystemExit(f"wheel 不存在：{wheel}")
        return wheel
    for directory in SEARCH_DIRS:
        if not directory.is_dir():
            continue
        candidates = sorted(directory.glob("*.whl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if candidates:
            return candidates[0]
    raise SystemExit("未找到 wheel：请先构建（例如 python -m pip wheel . --no-deps -w dist）")


def _check_contents(wheel: Path) -> dict:
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        missing = [item for item in REQUIRED_WHEEL if item not in names]
        forbidden = [
            name
            for name in names
            if any(name.startswith(part) for part in FORBIDDEN_PARTS)
            or ("_lib/" in name)
            or ("/tests/" in name)
            or name.endswith("conftest.py")
        ]
        hits: list[dict] = []
        for info in archive.infolist():
            if info.is_dir() or not info.filename.endswith((".py", ".html", ".js", ".css", ".json", ".yaml")):
                continue
            try:
                text = archive.read(info).decode("utf-8", errors="ignore")
            except Exception:  # noqa: BLE001
                continue
            for pattern, label in SENSITIVE_PATTERNS:
                if re.search(pattern, text):
                    hits.append({"file": info.filename, "term": label})
    if missing or forbidden or hits:
        raise SystemExit(
            json.dumps(
                {
                    "ok": False,
                    "wheel": wheel.name,
                    "missing": missing,
                    "forbidden": forbidden[:20],
                    "sensitive": hits[:20],
                },
                ensure_ascii=False,
            )
        )
    return {"ok": True, "files": len(names), "size": wheel.stat().st_size}


def _write_demo_plugin_zip(dest: Path) -> Path:
    manifest = {
        "schema": 1,
        "id": "demo-plugin",
        "name": "Demo Plugin",
        "version": "1.0.0",
        "apiVersion": "1",
        "activation": "on-demand",
        "entries": {"web": "web/index.mjs"},
        "contributes": {
            "nav": [{"path": "/demo-plugin", "label": "Demo", "icon": "play", "order": 100}],
            "routes": [
                {
                    "path": "/demo-plugin",
                    "title": "Demo",
                    "mode": "component",
                    "componentExport": "DemoPage",
                }
            ],
        },
    }
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        archive.writestr("web/index.mjs", "export const DemoPage = { template: '<div>demo</div>' }\n")
    return dest


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_port(port: int, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def _run(cmd: list[str], *, env: dict, cwd: Path, timeout: float = 60.0) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise SystemExit(
            f"命令失败（exit {proc.returncode}）：{' '.join(cmd)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_checksums(raw: bytes) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        digest, _, name = line.partition("  ")
        if digest and name:
            result[name.strip()] = digest.strip()
    return result


def _check_dist_bundles(wheel: Path, *, required: bool) -> dict | None:
    """检查 build_release 生成的 Windows/Linux 平台发行包；CI 用 --require-bundles 强制校验。"""
    if not wheel.name.startswith("apphub_core-"):
        if required:
            raise SystemExit(f"--require-bundles 只支持规范命名的 apphub_core wheel：{wheel.name}")
        return None
    version = wheel.name.split("-")[1]
    dist_dir = wheel.parent
    win_zip = dist_dir / f"apphub-{version}-windows.zip"
    linux_tgz = dist_dir / f"apphub-{version}-linux.tar.gz"
    if not win_zip.is_file() or not linux_tgz.is_file():
        if required:
            raise SystemExit(f"缺少平台发行包：{win_zip.name} 与 {linux_tgz.name} 必须同时存在")
        return None

    wheel_bytes = wheel.read_bytes()
    plugins_dir = dist_dir / "plugins"
    plugin_files = sorted(plugins_dir.glob("apphub-*.zip")) if plugins_dir.is_dir() else []
    if not plugin_files:
        raise SystemExit("dist/plugins 缺少官方插件 zip，无法核对平台发行包")
    expected_hashes = {wheel.name: _sha256(wheel_bytes)}
    expected_hashes.update({f"plugins/{item.name}": _sha256(item.read_bytes()) for item in plugin_files})
    expected_entries = [wheel.name, *(f"plugins/{item.name}" for item in plugin_files)]

    win_top = f"apphub-{version}-windows/"
    with zipfile.ZipFile(win_zip) as archive:
        names = set(archive.namelist())
        required_files = [
            "install.bat",
            "start.bat",
            "README.md",
            "README.en.md",
            "SHA256SUMS.txt",
            *expected_entries,
        ]
        missing = [name for name in required_files if f"{win_top}{name}" not in names]
        if missing:
            raise SystemExit(f"{win_zip.name} 缺少条目：{missing}")
        checksums = _read_checksums(archive.read(f"{win_top}SHA256SUMS.txt"))
        for name, digest in expected_hashes.items():
            if checksums.get(name) != digest:
                raise SystemExit(f"{win_zip.name} 的 SHA256SUMS 与 {name} 不一致")
        for script in ("install.bat", "start.bat"):
            body = archive.read(f"{win_top}{script}").decode("utf-8", errors="replace")
            if wheel.name not in body and script == "install.bat":
                raise SystemExit(f"{win_zip.name} 的 {script} 未引用 {wheel.name}")

    linux_top = f"apphub-{version}-linux/"
    with tarfile.open(linux_tgz, "r:gz") as archive:
        members = {member.name: member for member in archive.getmembers()}
        required_files = [
            "install.sh",
            "start.sh",
            "README.md",
            "README.en.md",
            "SHA256SUMS.txt",
            *expected_entries,
        ]
        missing = [name for name in required_files if f"{linux_top}{name}" not in members]
        if missing:
            raise SystemExit(f"{linux_tgz.name} 缺少条目：{missing}")
        for script in ("install.sh", "start.sh"):
            mode = members[f"{linux_top}{script}"].mode
            if not (mode & 0o111):
                raise SystemExit(f"{linux_tgz.name} 的 {script} 缺少可执行位")
        checksum_member = members[f"{linux_top}SHA256SUMS.txt"]
        handle = archive.extractfile(checksum_member)
        checksums = _read_checksums(handle.read() if handle else b"")
        for name, digest in expected_hashes.items():
            if checksums.get(name) != digest:
                raise SystemExit(f"{linux_tgz.name} 的 SHA256SUMS 与 {name} 不一致")

    return {
        "windows": {"path": str(win_zip), "size": win_zip.stat().st_size, "plugins": len(plugin_files)},
        "linux": {"path": str(linux_tgz), "size": linux_tgz.stat().st_size, "plugins": len(plugin_files)},
    }


def verify(wheel: Path) -> dict:
    content = _check_contents(wheel)
    dep_paths = [p for p in sys.path if p and Path(p).is_dir() and "site-packages" in p]
    temp_root = Path(tempfile.mkdtemp(prefix="apphub-release-check-"))
    venv_dir = temp_root / "venv"
    home = temp_root / "hub"
    summary: dict = {"wheel": str(wheel), "content": content}
    try:
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
        venv_bin = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        venv_python = venv_bin / ("python.exe" if os.name == "nt" else "python")
        apphub_exe = venv_bin / ("apphub.exe" if os.name == "nt" else "apphub")
        install = subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--no-deps", "--no-index", str(wheel)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if install.returncode != 0:
            raise SystemExit(f"临时 venv 安装 wheel 失败：{install.stdout}\n{install.stderr}")
        if not apphub_exe.is_file():
            raise SystemExit(f"wheel 未安装出 apphub 命令行入口：{apphub_exe}")

        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(dep_paths)
        env["PYTHONIOENCODING"] = "utf-8"
        env.pop("APPHUB_TOKEN", None)
        env.pop("APPHUB_HOME", None)

        # 1) 从临时 venv 导入，确认不是仓库源码
        import_check = _run(
            [
                str(venv_python),
                "-c",
                "import json, apphub; print(json.dumps({'file': apphub.__file__, 'version': apphub.__version__}))",
            ],
            env=env,
            cwd=temp_root,
        )
        import_result = json.loads(import_check.stdout.strip().splitlines()[-1])
        if str(venv_dir.resolve()) not in str(Path(import_result["file"]).resolve()):
            raise SystemExit(f"导入的 apphub 不是 wheel 安装产物：{import_result['file']}")
        summary["import"] = import_result

        # 2) CLI 初始化 + 装第三方 zip + 列表
        init_out = _run([str(apphub_exe), "init", "--home", str(home), "--profile", "bare", "--json"], env=env, cwd=temp_root)
        summary["init"] = json.loads(init_out.stdout)
        plugin_zip = _write_demo_plugin_zip(temp_root / "demo-plugin-1.0.0.zip")
        install_out = _run(
            [str(apphub_exe), "--home", str(home), "plugin", "install", str(plugin_zip), "--consent", "--json"],
            env=env,
            cwd=temp_root,
        )
        install_result = json.loads(install_out.stdout)
        installed = install_result.get("installed") or []
        if not installed or installed[0].get("id") != "demo-plugin":
            raise SystemExit(f"CLI 装插件结果不符合预期：{install_result}")
        summary["plugin_install"] = installed[0]
        if not (home / "data" / "plugins" / "demo-plugin@1.0.0" / "manifest.json").is_file():
            raise SystemExit("CLI 安装后未找到插件目录")
        state = json.loads((home / "data" / "plugins-state.json").read_text(encoding="utf-8"))
        if not state.get("plugins", {}).get("demo-plugin", {}).get("consent_digest"):
            raise SystemExit("CLI --consent 未写入同意摘要")
        list_out = _run([str(apphub_exe), "--home", str(home), "plugin", "list", "--json"], env=env, cwd=temp_root)
        listed = json.loads(list_out.stdout)
        if not any(item.get("id") == "demo-plugin" for item in listed.get("plugins", [])):
            raise SystemExit(f"CLI 插件列表未包含已装插件：{listed}")
        summary["plugin_list"] = listed

        # 2b) 可选：验证官方插件 zip 也能通过 CLI 安装（packages/ 已由 build_release 生成时）
        official_zip = APP_ROOT / "packages" / "apphub-notes-1.0.0.zip"
        if official_zip.is_file():
            official_out = _run(
                [str(apphub_exe), "--home", str(home), "plugin", "install", str(official_zip), "--json"],
                env=env,
                cwd=temp_root,
            )
            official = (json.loads(official_out.stdout).get("installed") or [{}])[0]
            if official.get("id") != "apphub-notes":
                raise SystemExit(f"官方插件 CLI 安装结果不符合预期：{official}")
            summary["official_plugin_install"] = official

        # 3) 启动服务并验证首页（wheel 内带 web/dist）
        port = _free_port()
        server = subprocess.Popen(
            [
                str(apphub_exe),
                "serve",
                "--home",
                str(home),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--profile",
                "bare",
            ],
            cwd=str(temp_root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            if not _wait_port(port, timeout=25.0):
                out = server.stdout.read() if server.stdout else ""
                raise SystemExit(f"wheel 安装后的服务未在端口 {port} 就绪：\n{out}")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                html = resp.read().decode("utf-8", errors="replace")
            if 'id="app"' not in html:
                raise SystemExit("首页未返回打包的 Web 入口（缺少 id=app）")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            if health.get("code") != 0:
                raise SystemExit(f"健康检查失败：{health}")
            summary["serve"] = {"url": f"http://127.0.0.1:{port}/", "health_code": health.get("code")}
        finally:
            server.terminate()
            try:
                server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
        summary["ok"] = True
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验证 apphub wheel 发布包")
    parser.add_argument("--wheel", default="", help="指定 wheel 路径（缺省自动查找 dist/.tmp/80-derived）")
    parser.add_argument(
        "--require-bundles",
        action="store_true",
        help="要求同目录存在 Windows/Linux 平台发行包并校验其内容与校验和",
    )
    args = parser.parse_args(argv)
    wheel = _find_wheel(args.wheel or None)
    summary = verify(wheel)
    bundles = _check_dist_bundles(wheel, required=bool(args.require_bundles))
    if bundles:
        summary["bundles"] = bundles
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
