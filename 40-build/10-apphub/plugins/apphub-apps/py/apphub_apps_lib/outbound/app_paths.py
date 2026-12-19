"""本机数据目录布局：托管应用、下载暂存、发布快照与上传暂存。

全部落在 `config` 同级目录下的 `data/`，与清单/设置分开：备份配置不会误带
几个 GB 的应用包，清理临时文件也不容易碰到配置。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AppPaths:
    """由 `config` 所在目录推导出的固定子目录；也允许测试直接给临时根。"""

    root: Path

    @property
    def apps(self) -> Path:
        return self.root / "apps"

    @property
    def downloads(self) -> Path:
        return self.root / "downloads"

    @property
    def uploads(self) -> Path:
        return self.root / "uploads"

    @property
    def published(self) -> Path:
        return self.root / "published"

    @property
    def staging(self) -> Path:
        return self.root / "staging"

    def ensure(self) -> None:
        for directory in (self.apps, self.downloads, self.uploads, self.published, self.staging):
            directory.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_config_dir(cls, config_dir: Path) -> "AppPaths":
        return cls(Path(config_dir).resolve().parent / "data")
