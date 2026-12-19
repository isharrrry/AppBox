"""PackageInstaller：zip 安全解压、单顶层目录平铺、目录名核对 6027、
重复安装幂等/内容冲突 6033、摘要稳定与 move_to_trash（Task 1.3）。
"""

from __future__ import annotations

import json
import stat
import zipfile
from pathlib import Path

import pytest

from apphub.adapters.outbound.pluginhost.package_installer import (
    PackageInstaller,
    package_digest,
)
from apphub.application.shared.errors import (
    CODE_PLUGIN_MANIFEST,
    CODE_PLUGIN_PACKAGE,
    AppError,
)


def manifest_dict(plugin_id: str = "demo", version: str = "1.0.0") -> dict:
    return {
        "schema": 1,
        "id": plugin_id,
        "name": "演示插件",
        "version": version,
        "apiVersion": "1",
        "entries": {"web": "web/index.mjs"},
    }


def make_plugin_dir(
    root: Path,
    plugin_id: str = "demo",
    version: str = "1.0.0",
    *,
    web_text: str = "export default 1\n",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        json.dumps(manifest_dict(plugin_id, version), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (root / "web").mkdir(exist_ok=True)
    (root / "web" / "index.mjs").write_text(web_text, encoding="utf-8")
    return root


def zip_files(
    zip_path: Path,
    entries: dict[str, str | bytes],
    *,
    symlinks: dict[str, str] | None = None,
) -> Path:
    with zipfile.ZipFile(zip_path, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
        for name, target in (symlinks or {}).items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, target)
    return zip_path


def plugin_zip_entries(
    *,
    plugin_id: str = "demo",
    version: str = "1.0.0",
    top: str | None = "demo@1.0.0",
    web_text: str = "export default 1\n",
) -> dict[str, str]:
    prefix = f"{top}/" if top else ""
    return {
        f"{prefix}manifest.json": json.dumps(manifest_dict(plugin_id, version), ensure_ascii=False),
        f"{prefix}web/index.mjs": web_text,
    }


@pytest.fixture()
def installer(tmp_path):
    plugins_dir = tmp_path / "data" / "plugins"
    return PackageInstaller(plugins_dir)


def visible_dirs(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(item.name for item in directory.iterdir() if item.is_dir() and not item.name.startswith("."))


# ---------------------------------------------------------------- zip 解压与平铺


def test_install_from_zip_flattens_single_top_directory(tmp_path, installer):
    zip_path = zip_files(
        tmp_path / "demo.zip",
        plugin_zip_entries(top="demo@1.0.0"),
    )
    installed = installer.install_from_zip(zip_path)
    assert installed.dir_name == "demo@1.0.0"
    assert installed.plugin_id == "demo"
    assert installed.version == "1.0.0"
    assert installed.path == installer.plugins_dir / "demo@1.0.0"
    assert (installed.path / "manifest.json").is_file()
    assert (installed.path / "web" / "index.mjs").is_file()
    # 不保留多余的顶层同名嵌套目录
    assert not (installed.path / "demo@1.0.0").exists()
    assert visible_dirs(installer.plugins_dir) == ["demo@1.0.0"]
    assert list(installer.plugins_dir.glob(".staging-*")) == []
    assert installed.digest == package_digest(installed.path)


def test_flat_zip_and_macosx_metadata_are_accepted(tmp_path, installer):
    flat_zip = zip_files(tmp_path / "flat.zip", plugin_zip_entries(top=None))
    flat = installer.install_from_zip(flat_zip)
    assert flat.dir_name == "demo@1.0.0"
    assert (flat.path / "web" / "index.mjs").is_file()

    # 再装另一个版本：带单一顶层目录 + __MACOSX 杂项（应被忽略后仍平铺）
    entries = plugin_zip_entries(version="1.1.0", top="demo@1.1.0")
    entries["__MACOSX/._manifest.json"] = "junk"
    zip_with_junk = zip_files(tmp_path / "junk.zip", entries)
    installed = installer.install_from_zip(zip_with_junk)
    assert installed.path == installer.plugins_dir / "demo@1.1.0"
    assert not (installed.path / "__MACOSX").exists()
    assert not (installed.path / "demo@1.1.0").exists()


def test_zip_with_non_canonical_single_top_directory_is_flattened(tmp_path, installer):
    # 单顶层目录名不是 <id>@<version> 时同样平铺安装，落位目录按 manifest 规范化
    entries = plugin_zip_entries(version="1.2.0", top="my-download-folder")
    zip_path = zip_files(tmp_path / "folder.zip", entries)
    installed = installer.install_from_zip(zip_path)
    assert installed.path == installer.plugins_dir / "demo@1.2.0"
    assert (installed.path / "manifest.json").is_file()
    assert not (installed.path / "my-download-folder").exists()


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil.txt",
        "/abs.txt",
        "C:/abs.txt",
        "a/../../evil.txt",
        "sub/../evil.txt",
        "demo@1.0.0/../../../evil.txt",
    ],
)
def test_zip_rejects_traversal_and_absolute_paths(tmp_path, installer, bad_name):
    entries = plugin_zip_entries(top="demo@1.0.0")
    entries[bad_name] = "escaped"
    zip_path = zip_files(tmp_path / "evil.zip", entries)

    with pytest.raises(AppError) as excinfo:
        installer.install_from_zip(zip_path)
    assert excinfo.value.code == CODE_PLUGIN_PACKAGE
    assert "越界" in excinfo.value.message
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "data" / "evil.txt").exists()
    assert visible_dirs(installer.plugins_dir) == []
    assert list(installer.plugins_dir.glob(".staging-*")) == []


def test_zip_rejects_symlink_entries(tmp_path, installer):
    entries = plugin_zip_entries(top="demo@1.0.0")
    zip_path = zip_files(
        tmp_path / "symlink.zip",
        entries,
        symlinks={"demo@1.0.0/link-to-etc": "/etc/passwd"},
    )
    with pytest.raises(AppError) as excinfo:
        installer.install_from_zip(zip_path)
    assert excinfo.value.code == CODE_PLUGIN_PACKAGE
    assert "符号链接" in excinfo.value.message
    assert visible_dirs(installer.plugins_dir) == []
    assert list(installer.plugins_dir.glob(".staging-*")) == []


def test_directory_name_mismatch_with_manifest_is_6027(tmp_path, installer):
    # ZIP 顶层目录自称 demo@9.9.9，但 manifest 写的是 demo@1.0.0 → 目录名校验失败
    zip_path = zip_files(
        tmp_path / "mismatch.zip",
        plugin_zip_entries(plugin_id="demo", version="1.0.0", top="demo@9.9.9"),
    )
    with pytest.raises(AppError) as excinfo:
        installer.install_from_zip(zip_path)
    assert excinfo.value.code == CODE_PLUGIN_MANIFEST
    assert "目录名" in excinfo.value.message
    assert visible_dirs(installer.plugins_dir) == []

    wrong_id_zip = zip_files(
        tmp_path / "wrong-id.zip",
        plugin_zip_entries(plugin_id="actual", version="1.0.0", top="other@1.0.0"),
    )
    with pytest.raises(AppError) as excinfo:
        installer.install_from_zip(wrong_id_zip)
    assert excinfo.value.code == CODE_PLUGIN_MANIFEST


# ---------------------------------------------------------------- 重复安装


def test_duplicate_install_idempotent_and_different_content_conflicts_6033(tmp_path, installer):
    zip_one = zip_files(tmp_path / "one.zip", plugin_zip_entries(top="demo@1.0.0"))
    first = installer.install_from_zip(zip_one)
    second = installer.install_from_zip(zip_one)
    assert second.path == first.path
    assert second.digest == first.digest
    assert second.dir_name == first.dir_name
    assert visible_dirs(installer.plugins_dir) == ["demo@1.0.0"]

    zip_two = zip_files(
        tmp_path / "two.zip",
        plugin_zip_entries(top="demo@1.0.0", web_text="export default 2\n"),
    )
    original_web = (first.path / "web" / "index.mjs").read_text(encoding="utf-8")
    with pytest.raises(AppError) as excinfo:
        installer.install_from_zip(zip_two)
    assert excinfo.value.code == CODE_PLUGIN_PACKAGE
    assert "内容不同" in excinfo.value.message
    # 冲突不改动已安装内容
    assert (first.path / "web" / "index.mjs").read_text(encoding="utf-8") == original_web


def test_install_from_dir_uses_canonical_target_name(tmp_path, installer):
    source = make_plugin_dir(tmp_path / "arbitrary-source-dir")
    installed = installer.install_from_dir(source)
    assert installed.dir_name == "demo@1.0.0"
    assert installed.path == installer.plugins_dir / "demo@1.0.0"
    assert (installed.path / "manifest.json").is_file()
    # 目标目录名始终是规范化 <id>@<version>，与源目录名无关
    assert visible_dirs(installer.plugins_dir) == ["demo@1.0.0"]

    # 相同源再装一次幂等
    again = installer.install_from_dir(source)
    assert again.digest == installed.digest


def test_install_from_dir_without_manifest_is_6027(tmp_path, installer):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(AppError) as excinfo:
        installer.install_from_dir(empty)
    assert excinfo.value.code == CODE_PLUGIN_MANIFEST


# ---------------------------------------------------------------- 摘要与卸载


def test_package_digest_stable_and_excludes_junk(tmp_path):
    root = make_plugin_dir(tmp_path / "pkg")
    base = package_digest(root)
    assert base == package_digest(root)

    # 缓存/系统垃圾不影响摘要
    junk_paths = [
        root / "__pycache__" / "a.cpython-314.pyc",
        root / "web" / "__pycache__" / "b.pyc",
        root / "web" / "old.pyc",
        root / "old.pyo",
        root / ".DS_Store",
        root / "web" / "Thumbs.db",
    ]
    for path in junk_paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"junk")
    assert package_digest(root) == base

    # 文件创建顺序不影响摘要
    copy_root = tmp_path / "copy"
    (copy_root / "web").mkdir(parents=True)
    (copy_root / "web" / "index.mjs").write_text("export default 1\n", encoding="utf-8")
    (copy_root / "manifest.json").write_text(
        json.dumps(manifest_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert package_digest(copy_root) == base

    # 真实内容变化必须改变摘要
    (root / "web" / "extra.txt").write_text("real\n", encoding="utf-8")
    changed = package_digest(root)
    assert changed != base
    (root / "web" / "extra.txt").unlink()
    assert package_digest(root) == base
    (root / "web" / "index.mjs").write_text("export default 2\n", encoding="utf-8")
    assert package_digest(root) != base


def test_digest_of_and_list_installed(tmp_path, installer):
    zip_path = zip_files(tmp_path / "demo.zip", plugin_zip_entries(top="demo@1.0.0"))
    installed = installer.install_from_zip(zip_path)
    assert installer.digest_of("demo@1.0.0") == installed.digest

    # 放一个坏目录进去，list_installed 不应拖垮整体
    broken = installer.plugins_dir / "broken@1.0.0"
    broken.mkdir()
    (broken / "manifest.json").write_text("{bad json", encoding="utf-8")

    items = {item["dir_name"]: item for item in installer.list_installed()}
    assert items["demo@1.0.0"]["id"] == "demo"
    assert items["demo@1.0.0"]["version"] == "1.0.0"
    assert items["demo@1.0.0"]["digest"] == installed.digest
    assert items["broken@1.0.0"]["error"]["code"] == CODE_PLUGIN_MANIFEST


def test_move_to_trash(tmp_path):
    plugins_dir = tmp_path / "data" / "plugins"
    trash_dir = tmp_path / "my-trash"
    installer = PackageInstaller(plugins_dir, trash_dir=trash_dir)
    zip_path = zip_files(tmp_path / "demo.zip", plugin_zip_entries(top="demo@1.0.0"))
    installed = installer.install_from_zip(zip_path)

    moved = installer.move_to_trash("demo@1.0.0")
    assert moved.exists() and moved.is_dir()
    assert moved.parent == trash_dir
    assert moved.name.startswith("demo@1.0.0")
    assert not installed.path.exists()
    assert visible_dirs(plugins_dir) == []
    assert (moved / "manifest.json").is_file()

    with pytest.raises(AppError) as excinfo:
        installer.move_to_trash("demo@1.0.0")
    assert excinfo.value.code == CODE_PLUGIN_MANIFEST


def test_cleanup_staging_removes_only_staging_dirs(tmp_path, installer):
    staging = installer.plugins_dir / ".staging-abc123"
    staging.mkdir(parents=True)
    (staging / "partial.txt").write_text("x", encoding="utf-8")
    stray_file = installer.plugins_dir / ".staging-file"
    stray_file.write_text("keep", encoding="utf-8")

    removed = installer.cleanup_staging()
    assert removed == [".staging-abc123"]
    assert not staging.exists()
    assert stray_file.exists()
