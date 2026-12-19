"""Outbound adapter entry: shared bundle tools live in application/apps/bundle_util.py."""

from __future__ import annotations

from apphub_apps_lib.apps.bundle_util import (
    BUNDLE_MANIFEST_NAMES,
    DEFAULT_MAX_UNZIP_BYTES,
    DEFAULT_MAX_UNZIP_FILES,
    build_file_manifest,
    build_zip,
    detect_entry_in_dir,
    detect_zip_entry,
    directory_size_bytes,
    extract_zip_safely,
    fallback_timestamp_version,
    read_bundle_manifest,
    read_exe_version,
    remove_path_quiet,
    safe_extract_zip,
    sanitize_filename,
    sha256_bytes,
    sha256_file,
)

__all__ = [
    "DEFAULT_MAX_UNZIP_BYTES",
    "DEFAULT_MAX_UNZIP_FILES",
    "BUNDLE_MANIFEST_NAMES",
    "sha256_bytes",
    "sha256_file",
    "safe_extract_zip",
    "extract_zip_safely",
    "build_zip",
    "build_file_manifest",
    "directory_size_bytes",
    "detect_entry_in_dir",
    "detect_zip_entry",
    "fallback_timestamp_version",
    "read_exe_version",
    "read_bundle_manifest",
    "sanitize_filename",
    "remove_path_quiet",
]
