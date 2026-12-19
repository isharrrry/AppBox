#!/usr/bin/env python3
"""把插件标准包目录打成 zip。

zip 内所有路径都以包目录名开头（解压根第一层即 `<id>@<version>/`），
与壳安装器识别单顶层目录的约定一致。

用法：
    python tools/pack_plugin_zip.py --src packages/<id>@<version> --out packages/<id>-<version>.zip
    python tools/pack_plugin_zip.py packages/<id>@<version> packages/<id>-<version>.zip

排除规则与 pyproject 打包一致：__pycache__、*.pyc、tests 目录、test_*.py、.DS_Store。
"""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

# Windows 管道（CI/IDE 捕获）默认按系统 ANSI 编码输出，中文提示会变乱码；
# 统一强制 UTF-8，与 Node 侧工具和大多数终端的解码方式一致。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

EXCLUDED_DIR_NAMES = frozenset({"__pycache__", "tests"})
EXCLUDED_FILE_NAMES = frozenset({".DS_Store"})


def _should_exclude(rel: Path) -> bool:
    # rel 是相对包根目录的路径；目录部分任意一段命中排除名单，整个子树都不进 zip。
    if any(part in EXCLUDED_DIR_NAMES for part in rel.parts[:-1]):
        return True
    name = rel.name
    if name in EXCLUDED_FILE_NAMES:
        return True
    if name.endswith(".pyc"):
        return True
    if name == "conftest.py":
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    return False


def build_zip(src: Path, out: Path) -> int:
    src = src.resolve()
    out = out.resolve()
    if not src.is_dir():
        print(f"[pack] 源目录不存在：{src}", file=sys.stderr)
        return 2
    if out.exists():
        out.unlink()

    files: list[tuple[Path, Path]] = []
    for path in src.rglob("*"):
        if not path.is_file():
            continue
        if path.resolve() == out:
            # 输出 zip 若恰好落在源目录内，不能把自己再打进去。
            continue
        rel = path.relative_to(src)
        if _should_exclude(rel):
            continue
        files.append((path, rel))
    files.sort(key=lambda item: item[1].as_posix())

    out.parent.mkdir(parents=True, exist_ok=True)
    top_dir = src.name
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, rel in files:
            zf.write(path, f"{top_dir}/{rel.as_posix()}")

    print(f"[pack] {src} -> {out}（{len(files)} 个文件，顶层目录 {top_dir}/）")
    return 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="把插件标准包目录打成 zip（保留单顶层目录）")
    parser.add_argument("src_pos", nargs="?", help="包目录（位置参数）")
    parser.add_argument("out_pos", nargs="?", help="输出 zip 路径（位置参数）")
    parser.add_argument("--src", dest="src_opt", help="包目录（--src 形式）")
    parser.add_argument("--out", dest="out_opt", help="输出 zip 路径（--out 形式）")
    args = parser.parse_args(argv)
    args.src = args.src_opt or args.src_pos
    args.out = args.out_opt or args.out_pos
    if not args.src or not args.out:
        parser.error("必须提供 --src <包目录> 与 --out <zip路径>（或两个位置参数）")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    return build_zip(Path(args.src), Path(args.out))


if __name__ == "__main__":
    raise SystemExit(main())
