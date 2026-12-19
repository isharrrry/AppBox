#!/usr/bin/env python3
"""把插件标准包转换为 AppBox 应用项工作区（计划 §5.3 / Task 7.3）。

生成两类文件到目标目录，供本地起静态 HTTP 源做端到端验收（不访问外网）：
- `<Uri>_<Version>.zip`：包根 `apphub.yaml`（services: []、plugins: [{path: "bundle"}]）
  + `bundle/`（标准插件包全部内容）；
- `ConfigAppList.yml`：旧 AppBox 目录格式，带 `AppHubPlugin: true` 提示位，
  `AppItemTypeCode: 0` 让现有下载 URL 规则直接拼出 `<Uri>_<Version>.zip`。

用法：
    python tools/make_appbox_workspace.py --out .tmp/appbox-demo --packages packages
    python tools/make_appbox_workspace.py --out out --packages packages --id apphub-apps
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path
from typing import Any, Iterable

# 允许从仓库任意 cwd 直接运行：把 `src/` 加进 sys.path 后复用 YAML 兼容层。
_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from apphub.yaml_compat import dump_yaml, load_yaml  # noqa: E402

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

_EXCLUDED_DIRS = frozenset({"__pycache__", "tests"})
_EXCLUDED_FILES = frozenset({".DS_Store", "Thumbs.db", "conftest.py"})


def _should_exclude(rel: Path) -> bool:
    """与 `tools/pack_plugin_zip.py` 同口径排除缓存/测试垃圾。"""
    if any(part in _EXCLUDED_DIRS for part in rel.parts[:-1]):
        return True
    name = rel.name
    if name in _EXCLUDED_FILES:
        return True
    if name.endswith((".pyc", ".pyo")):
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    return False


def _version_key(version: str):
    try:
        from apphub.application.pluginhost.loader_plan import version_sort_key

        return version_sort_key(version)
    except Exception:  # noqa: BLE001 - 解析失败时退回字符串排序
        return (0, 0, 0, (), str(version))


def _resolve_package_dir(packages_dir: Path, spec: str) -> Path:
    """把 `--id` 参数解析为包目录：支持 `<id>@<ver>`、绝对/相对目录或裸 `<id>`。"""
    raw = Path(spec)
    if raw.is_dir() and (raw / "manifest.json").is_file():
        return raw.resolve()
    direct = packages_dir / spec
    if direct.is_dir() and (direct / "manifest.json").is_file():
        return direct.resolve()
    matches = []
    if packages_dir.is_dir():
        for entry in packages_dir.iterdir():
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if not entry.name.startswith(f"{spec}@") or "@" not in entry.name:
                continue
            if not (entry / "manifest.json").is_file():
                continue
            matches.append(entry)
    if not matches:
        raise FileNotFoundError(f"找不到插件包：{spec}（packages={packages_dir}）")
    matches.sort(key=lambda item: _version_key(item.name.split("@", 1)[1]))
    return matches[-1].resolve()


def _list_package_dirs(packages_dir: Path) -> list[Path]:
    result: list[Path] = []
    if not packages_dir.is_dir():
        return result
    for entry in sorted(packages_dir.iterdir(), key=lambda item: item.name):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if "@" not in entry.name:
            continue
        if (entry / "manifest.json").is_file():
            result.append(entry.resolve())
    return result


def plugin_bundle_manifest(uri: str, version: str) -> dict[str, Any]:
    """AppBox 插件应用包的包根 `apphub.yaml` 内容（§5.3 推荐布局）。"""
    return {
        "schemaVersion": 1,
        "appId": uri,
        "version": version,
        "services": [],
        "plugins": [{"path": "bundle"}],
    }


def _human_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.2f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def _write_plugin_app_zip(pkg_dir: Path, uri: str, version: str, out_zip: Path) -> int:
    """写 `<Uri>_<Version>.zip`：根 apphub.yaml + bundle/ 标准插件包。"""
    if out_zip.exists():
        out_zip.unlink()
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    yaml_text = dump_yaml(plugin_bundle_manifest(uri, version))
    files: list[tuple[Path, str]] = []
    for path in pkg_dir.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(pkg_dir)
        if _should_exclude(rel):
            continue
        files.append((path, f"bundle/{rel.as_posix()}"))
    files.sort(key=lambda item: item[1])
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("apphub.yaml", yaml_text.encode("utf-8"))
        for path, arcname in files:
            archive.write(path, arcname)
    return len(files) + 1


def _catalog_entries(raw: Any) -> list[dict]:
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        entries = raw.get("AppList")
        if isinstance(entries, list):
            return [dict(item) for item in entries if isinstance(item, dict)]
    return []


def build_workspace(
    out_dir: Path | str,
    packages_dir: Path | str,
    ids: Iterable[str] | None = None,
    *,
    category: str = "apphub插件",
    description_override: str | None = None,
    update_catalog: bool = True,
) -> dict:
    """生成 AppBox 工作区并返回清单 `{out_dir, catalog, items: [...]}`。"""
    out = Path(out_dir).resolve()
    packages = Path(packages_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    if ids:
        pkg_dirs = [_resolve_package_dir(packages, str(item)) for item in ids]
    else:
        pkg_dirs = _list_package_dirs(packages)
    if not pkg_dirs:
        raise FileNotFoundError(f"packages 目录下没有可用插件包：{packages}")

    generated: list[dict] = []
    for pkg_dir in pkg_dirs:
        try:
            manifest = json.loads((pkg_dir / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"读取插件清单失败：{pkg_dir}（{exc}）") from exc
        if not isinstance(manifest, dict):
            raise ValueError(f"插件清单不是 JSON 对象：{pkg_dir}")
        uri = str(manifest.get("id") or "").strip()
        version = str(manifest.get("version") or "").strip()
        if not uri or not version:
            raise ValueError(f"插件清单缺少 id/version：{pkg_dir}")
        name = str(manifest.get("name") or uri)
        out_zip = out / f"{uri}_{version}.zip"
        file_count = _write_plugin_app_zip(pkg_dir, uri, version, out_zip)
        size = out_zip.stat().st_size
        entry = {
            "Name": name,
            "Uri": uri,
            "Version": version,
            "InitFile": "",
            "AppItemTypeCode": 0,
            "Category": category,
            "Description": description_override or f"含 apphub 插件的应用项：{name}",
            "Size": _human_size(size),
            "AppHubPlugin": True,
        }
        generated.append(
            {
                "id": uri,
                "version": version,
                "uri": uri,
                "name": name,
                "zip": str(out_zip),
                "size_bytes": size,
                "size_text": entry["Size"],
                "file_count": file_count,
                "catalog_entry": entry,
            }
        )

    catalog_path = out / "ConfigAppList.yml"
    existing: list[dict] = []
    if update_catalog and catalog_path.is_file():
        try:
            existing = _catalog_entries(load_yaml(catalog_path.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001 - 旧目录损坏时重建
            existing = []
    if update_catalog:
        keys = {(item["uri"], item["version"]) for item in generated}
        kept = [
            item
            for item in existing
            if (str(item.get("Uri") or item.get("UriKey") or ""), str(item.get("Version") or ""))
            not in keys
        ]
        merged = kept + [item["catalog_entry"] for item in generated]
        catalog_path.write_text(dump_yaml({"AppList": merged}), encoding="utf-8")

    return {
        "out_dir": str(out),
        "catalog": str(catalog_path),
        "items": [
            {key: value for key, value in item.items() if key != "catalog_entry"}
            for item in generated
        ],
        "catalog_entries": [item["catalog_entry"] for item in generated],
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="把插件包转换为 AppBox 应用项工作区（apphub.yaml + bundle/ + ConfigAppList.yml）")
    parser.add_argument("--out", required=True, help="输出工作区目录")
    parser.add_argument("--packages", default="packages", help="插件包目录（默认 packages）")
    parser.add_argument("--id", dest="ids", action="append", default=None, help="只处理指定插件 id（可重复）")
    parser.add_argument("--category", default="apphub插件", help="目录条目 Category")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        result = build_workspace(args.out, args.packages, args.ids, category=args.category)
    except Exception as exc:  # noqa: BLE001 - CLI 给人看的错误
        print(f"[workspace] 失败：{exc}", file=sys.stderr)
        return 2
    print(f"[workspace] 输出目录：{result['out_dir']}")
    print(f"[workspace] 目录清单：{result['catalog']}")
    for item in result["items"]:
        print(f"[workspace] {item['id']}@{item['version']} -> {item['zip']}（{item['size_text']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
