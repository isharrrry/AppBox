"""生成手动验收用的演示包与本地旧 AppBox 源（全部落在 examples/out，不入库）。

用法（apphub 目录下）：
    python examples/prepare_demo.py

生成：
- examples/out/demo-local-app/   可直接在「应用」页按本机目录导入（含 apphub.yaml 一个服务定义）
- examples/out/demo-bundle.zip   可直接拖入/上传的应用包
- examples/out/appbox-source/    可被 `python -m http.server 8899 --directory ...` 暴露的旧 AppBox 源

演示可执行文件取自系统自带 ping.exe（复制到包内改名 worker.exe），不需要编译或联网；
它只做「打印并等待」以演示托管服务的启动/停止，不是业务程序。
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "examples" / "out"

APPHUB_YAML = """\
schemaVersion: 1
appId: demo-ping
version: "1.0"
entry: worker.exe
services:
  - id: worker
    label: 演示值守进程
    group: 示例应用
    default_mode: run
    watchdog: false
    modes:
      run:
        executable: worker.exe
        args: ["-n", "120", "127.0.0.1"]
        cwd: .
        ports: []
        env: {}
"""

APPBOX_YAML = """\
AppList:
  - Name: 示例 ping 应用
    Uri: DemoPing
    Version: "1.0"
    InitFile: worker.exe
    Description: 从本地旧 AppBox 源下载的演示应用（含一个托管服务）
    Category: 示例
    AppItemTypeCode: 0
    Size: 1 KB
"""


def _system_exe() -> Path:
    windir = Path(os.environ.get("SystemRoot") or r"C:\Windows")
    for name in ("ping.exe", "where.exe"):
        candidate = windir / "System32" / name
        if candidate.is_file():
            return candidate
    raise SystemExit("找不到系统自带演示可执行文件（ping.exe/where.exe）")


def _zip_dir(src: Path, dest: Path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(src.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(src).as_posix())
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(buffer.getvalue())


def main() -> int:
    exe = _system_exe()
    OUT.mkdir(parents=True, exist_ok=True)

    local_app = OUT / "demo-local-app"
    if local_app.exists():
        shutil.rmtree(local_app)
    local_app.mkdir(parents=True)
    shutil.copy2(exe, local_app / "worker.exe")
    (local_app / "apphub.yaml").write_text(APPHUB_YAML, encoding="utf-8")
    (local_app / "readme.txt").write_text("apphub 手动验收演示应用\n", encoding="utf-8")

    _zip_dir(local_app, OUT / "demo-bundle.zip")

    source = OUT / "appbox-source"
    if source.exists():
        shutil.rmtree(source)
    source.mkdir(parents=True)
    (source / "ConfigAppList.yml").write_text(APPBOX_YAML, encoding="utf-8")
    shutil.copy2(OUT / "demo-bundle.zip", source / "DemoPing_1.0.zip")

    print(f"已生成：{OUT}")
    print("  1) 应用页 → 添加本机目录 →", local_app)
    print("  2) 应用页 → 上传/拖入 →", OUT / "demo-bundle.zip")
    print(
        "  3) 旧 AppBox 源：在 examples/out/appbox-source 上起静态服务，例如：\n"
        f"     python -m http.server 8899 --directory \"{source}\""
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
