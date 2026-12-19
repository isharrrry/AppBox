"""从旧 `deploy-hub` 目录迁移本机配置与数据到 `apphub`。

用法（工作目录 `40-build/10-apphub/`）：
    python -m apphub.host.migrate --dry-run
    python -m apphub.host.migrate

规则：
- 默认从 `<平台目录>/deploy-hub` 迁到 `<平台目录>/apphub`，也可用 `--from/--to` 指定；
- 只复制本机配置、运行态、笔记与日志；不复制 `.venv`、`web/node_modules`、`web/dist`（新环境重建/重构建）；
- 目标已有同内容文件则跳过（可重入）；目标已有不同内容则列入 `conflicts` 并整批不写（除加 `--force`）；
- 不删除、不改写旧目录：保留只读备份，便于回退；
- 发现配置里仍引用旧目录绝对路径时给出 warning（不自动改写）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import time
from pathlib import Path

from apphub.host.settings import resolve_home
from apphub.yaml_compat import load_yaml

# 需要迁移的相对路径（目录或文件）
MIGRATE_ITEMS = (
    "config/services.yaml",
    "config/services.local.yaml",
    "config/console-settings.json",
    "config/resource-report.json",
    "config/runstate.json",
    "config/legends",
    "config/notes",
    "logs",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _files_under(root: Path, rel: str) -> list[str]:
    source = root / rel
    if source.is_file():
        return [rel]
    if not source.is_dir():
        return []
    return sorted(
        (Path(rel) / item.relative_to(source)).as_posix()
        for item in source.rglob("*")
        if item.is_file()
    )


def _validate_config(old_dir: Path, warnings: list[str]) -> None:
    """校验能解析的 JSON/YAML；坏文件只记问题，不阻断其它文件迁移。"""
    for rel in ("config/services.yaml", "config/services.local.yaml"):
        path = old_dir / rel
        if path.is_file():
            try:
                load_yaml(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"{rel} 不是合法 YAML：{exc}")
    for rel in ("config/console-settings.json", "config/resource-report.json", "config/runstate.json"):
        path = old_dir / rel
        if path.is_file():
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"{rel} 不是合法 JSON：{exc}")


def migrate(old_dir: Path, new_dir: Path, *, dry_run: bool = False, force: bool = False) -> dict:
    old_dir = Path(old_dir).resolve()
    new_dir = Path(new_dir).resolve()
    if old_dir == new_dir:
        raise ValueError("源目录与目标目录相同，无需迁移")
    if not old_dir.is_dir():
        # 默认源目录在改名完成后本来就不存在：这不是故障，给出明确空结果便于脚本化调用。
        return {
            "old_dir": str(old_dir),
            "new_dir": str(new_dir),
            "dry_run": dry_run,
            "exists": False,
            "copied": [],
            "identical": [],
            "conflicts": [],
            "warnings": [f"旧目录不存在，无需迁移：{old_dir}"],
            "migrated": False,
        }
    warnings: list[str] = []
    _validate_config(old_dir, warnings)

    copies: list[str] = []
    identical: list[str] = []
    conflicts: list[str] = []
    for rel in MIGRATE_ITEMS:
        for child in _files_under(old_dir, rel):
            source = old_dir / child
            target = new_dir / child
            if target.is_file() and _sha256(target) == _sha256(source):
                identical.append(child)
                continue
            if target.exists():
                conflicts.append(child)
                continue
            copies.append(child)

    old_marker = str(old_dir).replace("\\", "/").lower()
    for rel in copies:
        if not rel.startswith("config/"):
            continue
        try:
            text = (old_dir / rel).read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            continue
        if old_marker and old_marker in text.replace("\\", "/"):
            warnings.append(f"{rel} 仍引用旧目录绝对路径，请迁移后按新目录检查")

    written: list[str] = []
    if force and (copies or conflicts):
        targets = copies + conflicts
        if not dry_run:
            for rel in targets:
                source = old_dir / rel
                target = new_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                written.append(rel)
                if _sha256(target) != _sha256(source):
                    raise OSError(f"校验失败：{rel}")
        copies = targets
        conflicts = []
    elif copies and not conflicts:
        if not dry_run:
            for rel in copies:
                source = old_dir / rel
                target = new_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                written.append(rel)
                # 写后校验，防止磁盘问题造成半截文件
                if _sha256(target) != _sha256(source):
                    raise OSError(f"校验失败：{rel}")

    return {
        "old_dir": str(old_dir),
        "new_dir": str(new_dir),
        "dry_run": dry_run,
        "exists": True,
        "copied": written if not dry_run else copies,
        "identical": identical,
        "conflicts": conflicts,
        "warnings": warnings,
        "migrated": not conflicts and not dry_run,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从旧 deploy-hub 目录迁移本机数据到 apphub")
    default_root = resolve_home()
    parser.add_argument("--from", dest="old_dir", default=str(default_root.parent / "deploy-hub"))
    parser.add_argument("--to", dest="new_dir", default=str(default_root))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help="目标有不同内容时覆盖（默认整批不写）")
    parser.add_argument("--upgrade", action="store_true", help="把旧单体 0.1.0 数据目录升级为插件化布局（备份+seed+启用官方插件）")
    parser.add_argument("--profile", default="standard", choices=["bare", "standard", "ops"], help="升级后的 profile（默认 standard）")
    parser.add_argument("--packages", default=str(default_root / "packages"), help="构建产物 packages/ 目录")
    parser.add_argument("--export-compat-settings", action="store_true", help="回退旧单体前，把插件 Tab 新改的设置导出写回 console-settings.json")
    args = parser.parse_args(argv)
    if args.export_compat_settings:
        result = export_compat_settings(Path(args.new_dir), dry_run=args.dry_run)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.upgrade:
        result = upgrade_to_pluginized(
            Path(args.new_dir),
            packages_dir=Path(args.packages),
            profile=args.profile,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if not result.get("errors") else 2
    result = migrate(Path(args.old_dir), Path(args.new_dir), dry_run=args.dry_run, force=args.force)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not result["conflicts"] else 2


# ---------------------------------------------------------------- 插件化升级与回退（Task 8.2）

OFFICIAL_IDS = (
    "apphub-services",
    "apphub-events",
    "apphub-resource",
    "apphub-notes",
    "apphub-apps",
    "apphub-theme",
)

_BACKUP_ITEMS = (
    "config/services.yaml",
    "config/services.local.yaml",
    "config/console-settings.json",
    "config/resource-report.json",
    "config/credentials.json",
    "config/runstate.json",
)

# 回退导出映射：插件设置字段 -> 旧 console-settings.json 字段
_EXPORT_MAPPING = {
    "apphub-theme": {
        "app_title": "app_title",
        "app_subtitle": "app_subtitle",
        "logo": "logo",
    },
    "apphub-services": {
        "tick_interval_s": "tick_interval_s",
        "log_keep_days": "log_keep_days",
        "port_labels": "port_labels",
        "process_labels": "process_labels",
    },
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _latest_package(packages_dir: Path, plugin_id: str) -> Path | None:
    """在 packages/ 里按 `<id>@<ver>` 目录名找最高版本（版本比较交给 loader_plan）。"""
    if not packages_dir.is_dir():
        return None
    from apphub.application.pluginhost.loader_plan import version_sort_key

    candidates = []
    for entry in packages_dir.iterdir():
        if not entry.is_dir() or not entry.name.startswith(plugin_id + "@"):
            continue
        if not (entry / "manifest.json").is_file():
            continue
        version = entry.name.split("@", 1)[1]
        candidates.append((version_sort_key(version), entry))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def upgrade_to_pluginized(
    app_dir: Path,
    *,
    packages_dir: Path,
    profile: str = "standard",
    dry_run: bool = False,
) -> dict:
    """把旧单体 0.1.0 的 apphub 数据目录升级为插件化布局（可重入）。

    步骤：
    1. 备份 `config/` 下关键文件到 `backups/pre-plugin-<ts>/`，并写 `backup-manifest.json`
       （逐文件大小 + SHA-256 清单；不复制 GB 级应用包，只记录 data/ 关键文件清单）；
    2. 按 `profile` 把 `packages/` 的官方插件幂等 seed 到 `data/plugins/`；
    3. 写 `data/plugins-state.json`：`profile` + 启用 6 个官方插件（`origin=seed`）。
    """
    app_dir = Path(app_dir).resolve()
    packages_dir = Path(packages_dir).resolve()
    data_dir = app_dir / "data"
    plugins_dir = data_dir / "plugins"
    state_path = data_dir / "plugins-state.json"
    warnings: list[str] = []
    errors: list[dict] = []
    result: dict = {
        "app_dir": str(app_dir),
        "profile": profile,
        "dry_run": dry_run,
        "backup_dir": "",
        "seeded": [],
        "skipped": [],
        "enabled": [],
        "warnings": warnings,
        "errors": errors,
    }
    if profile not in ("bare", "standard", "ops"):
        raise ValueError(f"未知 profile：{profile}")

    if not dry_run:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup_dir = app_dir / "backups" / f"pre-plugin-{stamp}"
        suffix = 1
        while backup_dir.exists():
            backup_dir = app_dir / "backups" / f"pre-plugin-{stamp}-{suffix}"
            suffix += 1
        backup_dir.mkdir(parents=True, exist_ok=True)
        manifest: dict = {"created_at": stamp, "app_dir": str(app_dir), "files": {}, "data_listing": {}}
        for rel in _BACKUP_ITEMS:
            source = app_dir / rel
            if not source.is_file():
                continue
            target = backup_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            manifest["files"][rel] = {"size": source.stat().st_size, "sha256": _sha256_file(source)}
        if data_dir.is_dir():
            for child in sorted(data_dir.iterdir()):
                if child.name.startswith("."):
                    continue
                info = {"kind": "dir" if child.is_dir() else "file"}
                if child.is_file():
                    info["size"] = child.stat().st_size
                manifest["data_listing"][child.name] = info
        (backup_dir / "backup-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        result["backup_dir"] = str(backup_dir)

    seeded_versions: dict[str, str] = {}
    if profile in ("standard", "ops"):
        for plugin_id in OFFICIAL_IDS:
            package = _latest_package(packages_dir, plugin_id)
            if package is None:
                warnings.append(f"packages/ 缺少官方插件 {plugin_id}（跳过 seed）")
                continue
            target = plugins_dir / package.name
            seeded_versions[plugin_id] = package.name.split("@", 1)[1]
            if (target / "manifest.json").is_file():
                result["skipped"].append(package.name)
                continue
            result["seeded"].append(package.name)
            if dry_run:
                continue
            plugins_dir.mkdir(parents=True, exist_ok=True)
            staging = plugins_dir / f".staging-upgrade-{plugin_id}"
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            shutil.copytree(package, staging)
            # Windows 上目录改名偶发被索引器/杀软短暂占用（WinError 5/32），复用带退避重试的替换。
            from apphub.adapters.outbound.pluginhost.package_installer import _replace_dir_with_retry

            _replace_dir_with_retry(staging, target)

    state: dict = {"profile": profile, "plugins": {}, "preferred_providers": {}, "route_overrides": {}}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state.update({k: v for k, v in loaded.items() if k in ("plugins", "preferred_providers", "route_overrides")})
        except (OSError, ValueError):
            warnings.append("已有 plugins-state.json 无法解析，将按升级结果重写")
    state["profile"] = profile
    plugins_state = state.setdefault("plugins", {})
    if profile in ("standard", "ops"):
        for plugin_id in OFFICIAL_IDS:
            if plugin_id not in seeded_versions and not (plugins_dir / plugin_id).exists():
                # 仍把已存在的目录算上（重入/离线已安装）
                existing = [p for p in plugins_dir.glob(plugin_id + "@*")] if plugins_dir.is_dir() else []
                if not existing:
                    continue
            entry = plugins_state.setdefault(plugin_id, {})
            entry.setdefault("origin", "seed")
            entry.setdefault("consent_digest", None)
            entry.setdefault("pinned", False)
            entry.setdefault("install_refs", [])
            entry["enabled"] = True
            result["enabled"].append(plugin_id)
    if not dry_run:
        from apphub.adapters.outbound.pluginhost.state_store import atomic_write_json

        atomic_write_json(state_path, state)
    result["state_path"] = str(state_path)
    return result


def export_compat_settings(app_dir: Path, *, dry_run: bool = False) -> dict:
    """回退旧单体前，把插件 Tab 里新改的品牌/服务偏好显式导出回 `console-settings.json`。

    默认回退**不会**自动回灌升级后新改的设置（它们留在 `data/plugin-data/`，旧文件旧键原样保留）；
    只有显式执行本函数（`python -m apphub.host.migrate --export-compat-settings`）才写回。
    """
    app_dir = Path(app_dir).resolve()
    data_dir = app_dir / "data"
    console_path = app_dir / "config" / "console-settings.json"
    legacy: dict = {}
    if console_path.is_file():
        try:
            loaded = json.loads(console_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                legacy = loaded
        except (OSError, ValueError):
            legacy = {}
    updated: dict = {}
    skipped: list[str] = []
    for plugin_id, mapping in _EXPORT_MAPPING.items():
        settings_path = data_dir / "plugin-data" / plugin_id / "settings.json"
        if not settings_path.is_file():
            skipped.append(plugin_id)
            continue
        try:
            raw = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            skipped.append(plugin_id)
            continue
        values = raw.get("values") if isinstance(raw, dict) else None
        if not isinstance(values, dict):
            skipped.append(plugin_id)
            continue
        for new_key, old_key in mapping.items():
            if new_key not in values:
                continue
            value = values[new_key]
            if isinstance(value, dict) and "credential_ref" in value:
                continue
            legacy[old_key] = value
            updated[old_key] = value
    result = {
        "app_dir": str(app_dir),
        "console_settings_path": str(console_path),
        "updated": sorted(updated),
        "skipped_plugins": skipped,
        "dry_run": dry_run,
    }
    if not dry_run and updated:
        console_path.parent.mkdir(parents=True, exist_ok=True)
        staging = console_path.with_name(console_path.name + ".tmp")
        staging.write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8")
        staging.replace(console_path)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
