"""独立打包 / 归档校验 / 安装文件清单对比工具（出站适配器入口）。

工具本身只依赖标准库，为了满足「application 不反向依赖 adapters」的依赖方向门禁，
实现放在 `application/publishing/archive.py`（不依赖任何具体存储/入站技术），
这里按原 API 原样转出，供入站/测试/其它适配器继续通过
`apphub_apps_lib.outbound.package_io` 使用。
"""

from __future__ import annotations

from apphub_apps_lib.publishing.archive import (
    CHUNK_SIZE,
    DEFAULT_MAX_MEMBERS,
    DEFAULT_MAX_UNCOMPRESSED,
    EXCLUDED_DIRS,
    EXCLUDED_FILENAMES,
    EXCLUDED_FILE_SUFFIXES,
    build_archive,
    diff_install_files,
    inspect_zip_bytes,
    normalize_rel_path,
    parse_install_manifest,
    plan_publish_files,
    prune_empty_dirs,
    sha256_bytes,
    sha256_file,
)

__all__ = [
    "CHUNK_SIZE",
    "DEFAULT_MAX_MEMBERS",
    "DEFAULT_MAX_UNCOMPRESSED",
    "EXCLUDED_DIRS",
    "EXCLUDED_FILENAMES",
    "EXCLUDED_FILE_SUFFIXES",
    "build_archive",
    "diff_install_files",
    "inspect_zip_bytes",
    "normalize_rel_path",
    "parse_install_manifest",
    "plan_publish_files",
    "prune_empty_dirs",
    "sha256_bytes",
    "sha256_file",
]
