"""测试夹具：把 `plugins/<id>/` 源码临时装配成 `packages/<id>@<ver>/` 标准插件包。

不需要先跑 Vite 构建前端产物：这里给 `entries.web` 放一个占位 `web/index.mjs`，
Python 侧与插件路由/设置/manifest 均用真实插件源码，测试快且不依赖外部构建。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[3]  # apphub/
PLUGINS_SRC = APP_ROOT / "plugins"
OFFICIAL_IDS = (
    "apphub-services",
    "apphub-events",
    "apphub-resource",
    "apphub-notes",
    "apphub-apps",
    "apphub-theme",
)


def stage_official_packages(
    target_dir: Path,
    *,
    ids: tuple[str, ...] | list[str] | None = None,
    with_web_placeholder: bool = True,
) -> Path:
    """复制官方插件源码到 `<target_dir>/<id>@<version>/`，返回 target_dir。"""
    target = Path(target_dir)
    target.mkdir(parents=True, exist_ok=True)
    for plugin_id in ids or OFFICIAL_IDS:
        source = PLUGINS_SRC / plugin_id
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        package_dir = target / f"{plugin_id}@{manifest['version']}"
        package_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / "manifest.json", package_dir / "manifest.json")
        if (source / "py").is_dir():
            shutil.copytree(
                source / "py",
                package_dir / "py",
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store", "tests", "conftest.py"),
            )
        web_entry = manifest.get("entries", {}).get("web")
        if web_entry:
            web_file = package_dir / web_entry
            web_file.parent.mkdir(parents=True, exist_ok=True)
            if with_web_placeholder and not web_file.is_file():
                web_file.write_text(
                    "// 测试占位：真实产物由 tools/build_plugins.mjs 生成\nexport default { name: 'Stub' }\n",
                    encoding="utf-8",
                )
    return target


__all__ = ["stage_official_packages", "OFFICIAL_IDS", "APP_ROOT", "PLUGINS_SRC"]
