"""官方插件的 profile 驱动幂等 seed（计划 §4.3 启动步骤 3 / §6.3 / Task 1.5）。

设计要点：
- `packages/` 是构建产物（`<id>@<version>/`），`data/plugins/` 是运行期唯一扫描根；
- seed 只负责把官方包**幂等复制**到 `data/plugins/`，不覆盖已存在目录；
- 是否 seed、以及 seed 后默认启用哪些插件由 profile 决定：
  - `bare`：不 seed（空架子）；
  - `standard`：seed 全部官方插件，并在首次登记时默认启用；
  - `ops`：同 `standard`，并由运行时额外对 `apphub-services` 做硬保底。
- 这里只做文件复制与包发现，不改 `plugins-state.json`；状态写入由 `PluginRuntime`
  与 profile 在同一原子事务里更新（避免半写）。
"""

from __future__ import annotations

import logging
from pathlib import Path

from apphub.application.pluginhost.loader_plan import version_sort_key
from apphub.application.pluginhost.manifest import load_manifest_file
from apphub.application.pluginhost.model import PluginManifest
from apphub.application.shared.errors import AppError

logger = logging.getLogger("apphub.pluginhost.seed")

# 六个官方插件 id：仅这些 id 视作可信官方（免 consent）。
OFFICIAL_PLUGIN_IDS = (
    "apphub-services",
    "apphub-events",
    "apphub-resource",
    "apphub-notes",
    "apphub-apps",
    "apphub-theme",
)
OFFICIAL_PLUGIN_ID_SET = frozenset(OFFICIAL_PLUGIN_IDS)

PROFILES = ("bare", "standard", "ops")


def normalize_profile(value: str | None, *, default: str = "bare") -> str:
    """规范化 profile 取值；非法值回退 default 并记警告（避免一个环境变量拼错让壳起不来）。"""
    text = str(value or "").strip().lower()
    if not text:
        return default
    if text in PROFILES:
        return text
    logger.warning("未知 APPHUB_PROFILE=%r，已回退 %s", value, default)
    return default


def _iter_package_dirs(packages_dir: Path) -> list[tuple[Path, PluginManifest]]:
    """扫描 `packages/<id>@<version>/` 下清单可解析的包目录。"""
    found: list[tuple[Path, PluginManifest]] = []
    if not packages_dir.is_dir():
        return found
    for entry in sorted(packages_dir.iterdir()):
        if not entry.is_dir() or entry.name.startswith(".") or "@" not in entry.name:
            continue
        try:
            manifest = load_manifest_file(entry / "manifest.json", dir_name=entry.name, check_entry_files=True)
        except AppError as exc:
            logger.warning("跳过不可解析的插件包目录 %s：%s", entry.name, exc.message)
            continue
        found.append((entry, manifest))
    return found


def latest_official_packages(packages_dir: Path) -> dict[str, tuple[str, Path, PluginManifest]]:
    """每个官方 id 取 packages/ 里最高 semver 的包目录；返回 `{id: (version, dir, manifest)}`。"""
    grouped: dict[str, list[tuple[str, Path, PluginManifest]]] = {}
    for entry, manifest in _iter_package_dirs(Path(packages_dir)):
        if manifest.id not in OFFICIAL_PLUGIN_ID_SET:
            continue
        grouped.setdefault(manifest.id, []).append((manifest.version, entry, manifest))
    latest: dict[str, tuple[str, Path, PluginManifest]] = {}
    for plugin_id, items in grouped.items():
        # 最高版本排前面；同版本按目录名稳定排序
        items.sort(key=lambda item: (version_sort_key(item[0]), item[1].name), reverse=True)
        latest[plugin_id] = items[0]
    return latest


def installed_official_ids(plugins_dir: Path) -> list[str]:
    """运行期目录里已经存在的官方插件 id（任意版本，目录名 `<id>@...`）。"""
    plugins_dir = Path(plugins_dir)
    if not plugins_dir.is_dir():
        return []
    present: set[str] = set()
    for entry in plugins_dir.iterdir():
        if not entry.is_dir() or entry.name.startswith(".") or "@" not in entry.name:
            continue
        plugin_id = entry.name.split("@", 1)[0]
        if plugin_id in OFFICIAL_PLUGIN_ID_SET:
            present.add(plugin_id)
    return sorted(present)


def seed_for_profile(
    *,
    profile: str,
    packages_dir: Path,
    plugins_dir: Path,
    installer,
    seed_enabled: bool | None = None,
) -> dict:
    """按 profile 幂等复制官方插件包到运行期目录。

    返回 `{copied, skipped, present, errors}`：
    - `copied`：本次新复制进去的目录名；
    - `skipped`：目标目录已存在、按幂等规则跳过的目录名；
    - `present`：当前运行期目录里存在的官方插件 id；
    - `errors`：复制失败项（不抛出，由运行时在诊断里展示）。
    """
    profile = normalize_profile(profile)
    packages_dir = Path(packages_dir)
    plugins_dir = Path(plugins_dir)
    result: dict = {
        "profile": profile,
        "copied": [],
        "skipped": [],
        "present": [],
        "errors": [],
    }
    # seed_enabled=None 表示跟随 profile；显式 True/False 可覆盖复制与否，
    # 但 ops 的 apphub-services 硬保底在运行时另外处理（这里只在允许 seed 时复制）。
    do_seed = (profile in ("standard", "ops")) if seed_enabled is None else bool(seed_enabled)
    if not do_seed:
        result["present"] = installed_official_ids(plugins_dir)
        return result

    latest = latest_official_packages(packages_dir)
    plugins_dir.mkdir(parents=True, exist_ok=True)
    for plugin_id in sorted(latest):
        version, source_dir, _manifest = latest[plugin_id]
        target = plugins_dir / f"{plugin_id}@{version}"
        if target.exists():
            # 幂等：已存在同版本目录不覆盖（哪怕外部改过内容，也留给用户/恢复流程处理）
            result["skipped"].append(target.name)
            continue
        try:
            # 安装器内部先落 `.staging-*` 再原子改名，复制中途崩也不会留半截目录
            installed = installer.install_from_dir(source_dir)
            result["copied"].append(installed.dir_name)
        except Exception as exc:  # noqa: BLE001 - 单个包损坏不拖垮启动
            logger.warning("seed 官方插件 %s 失败：%s", plugin_id, exc)
            result["errors"].append({"id": plugin_id, "version": version, "message": str(exc)})
    result["present"] = installed_official_ids(plugins_dir)
    return result


def available_official_packages(packages_dir: Path) -> list[dict]:
    """列出 packages/ 下可一键安装的官方包（每个目录一条，按 id/版本倒序）。"""
    packages_dir = Path(packages_dir)
    items: list[dict] = []
    if not packages_dir.is_dir():
        return items
    for entry, manifest in _iter_package_dirs(packages_dir):
        if manifest.id not in OFFICIAL_PLUGIN_ID_SET:
            continue
        zip_path = packages_dir / f"{manifest.id}-{manifest.version}.zip"
        items.append(
            {
                "id": manifest.id,
                "name": manifest.name,
                "version": manifest.version,
                "apiVersion": manifest.api_version,
                "dirName": manifest.dir_name,
                "packageId": manifest.dir_name,
                "description": str(manifest.raw.get("description") or ""),
                "permissions": list(manifest.permissions),
                "hasZip": zip_path.is_file(),
                "path": str(entry),
            }
        )
    items.sort(key=lambda item: (item["id"], version_sort_key(item["version"])), reverse=True)
    return items


__all__ = [
    "OFFICIAL_PLUGIN_IDS",
    "OFFICIAL_PLUGIN_ID_SET",
    "PROFILES",
    "normalize_profile",
    "latest_official_packages",
    "installed_official_ids",
    "seed_for_profile",
    "available_official_packages",
]
