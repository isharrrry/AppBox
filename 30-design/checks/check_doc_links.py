#!/usr/bin/env python3
"""检查仓库 Markdown 相对链接是否都能解析。

用法（仓库根或任意目录）：
    python 30-design/checks/check_doc_links.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
SKIP_PARTS = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    "data",
    "logs",
    "packages",
    "dist",
    ".tmp",
    "web",
}
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
REF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*(\S+)")


def _skip(path: Path) -> bool:
    rel = path.relative_to(ROOT)
    if any(part in SKIP_PARTS for part in rel.parts):
        return True
    parts = rel.parts
    if len(parts) >= 4 and parts[0] == "40-build" and parts[1] == "10-apphub" and parts[2] in ("plugins", "web", "examples"):
        # 保留插件/共享层文档，但跳过构建产物目录 plugins/<id>/web
        if parts[2] == "plugins" and "web" in parts:
            return True
    return False


def _strip_code(text: str) -> str:
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = re.sub(r"`[^`\n]*`", "", text)
    return text


def check_file(path: Path) -> list[tuple[str, str]]:
    text = _strip_code(path.read_text(encoding="utf-8", errors="replace"))
    bad: list[tuple[str, str]] = []
    targets = []
    for line in text.splitlines():
        m = REF_RE.match(line)
        if m:
            targets.append(m.group(1))
    for m in LINK_RE.finditer(text):
        targets.append(m.group(1).strip())
    for raw in targets:
        target = raw.strip().strip("<>")
        if not target or target.startswith(("#", "http://", "https://", "mailto:", "data:")):
            continue
        if " " in target and not target.startswith("<"):
            target = target.split(" ", 1)[0]
        target = unquote(target.split("#", 1)[0])
        if not target:
            continue
        candidate = (path.parent / target).resolve()
        try:
            candidate.relative_to(ROOT)
        except ValueError:
            bad.append((str(path.relative_to(ROOT)), raw))
            continue
        if not candidate.exists():
            bad.append((str(path.relative_to(ROOT)), raw))
    return bad


def main() -> int:
    md_files = [
        p
        for p in ROOT.rglob("*.md")
        if not _skip(p) and ".git" not in p.parts and ".venv" not in p.parts
    ]
    failures: list[tuple[str, str]] = []
    for path in sorted(md_files):
        failures.extend(check_file(path))
    print(f"扫描 Markdown：{len(md_files)} 个文件，失效链接 {len(failures)} 条")
    for source, target in failures:
        print(f"  FAIL {source} -> {target}")
    if failures:
        return 1
    print("全部通过：相对链接均可解析。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
