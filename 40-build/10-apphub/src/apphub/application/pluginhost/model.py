"""插件契约的数据模型与常量（§4.2 唯一事实源的代码化）。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# 宿主当前插件 API 主版本；manifest.apiVersion 主版本不等于它即 incompatible。
PLUGIN_API_VERSION = "1"
PLUGIN_MANIFEST_SCHEMA = 1

PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)?$")
# FQN 的 `<object>.<action>` 整体正则（与计划 §3/§4.2 一致）。
CAPABILITY_PART_RE = re.compile(r"^[a-z0-9]+([-.][a-z0-9]+)*$")

PERMISSIONS = (
    "process.manage",
    "process.kill-any",
    "fs.host-read",
    "fs.host-write",
    "net.outbound",
    "repo.credentials",
    "shell.admin",
)
PERMISSION_LABELS = {
    "process.manage": "可拉起/停止本机被管服务进程",
    "process.kill-any": "可结束任意本机进程（结束端口占用）",
    "fs.host-read": "可读取本机文件（限于受控入口）",
    "fs.host-write": "可写本机文件（插件私有目录与受控数据目录）",
    "net.outbound": "可发起外部网络连接（下载/上报）",
    "repo.credentials": "可使用仓库访问令牌等凭据",
    "shell.admin": "可管理插件与宿主级设置（高风险）",
}

ACTIVATIONS = ("startup", "on-demand")

# 槽位：核心槽禁止 replace/block/hide（违反报 6030）；其余为非核心槽（冲突条目拒载记诊断）。
CORE_SLOTS = frozenset(
    {
        "shell.skeleton",
        "shell.settings",
        "shell.plugin-manager",
        "shell.login",
        "shell.safe-mode",
    }
)
KNOWN_SLOTS = CORE_SLOTS | frozenset(
    {
        "shell.topbar.status",
        "shell.topbar.actions",
        "shell.welcome",
    }
)
SLOT_MODES = ("append", "prepend", "replace", "block", "hide")
ENTRY_MODES = ("component", "mount")
MODE_DEFAULT_EXPORT = {"component": "default", "mount": "mount"}

CONTRIBUTES_KEYS = frozenset({"nav", "routes", "settingsTabs", "slots", "capabilities"})

# 运行态单值（§4.3 唯一状态表）。
STATE_DISABLED = "disabled"
STATE_PENDING_CONSENT = "pending_consent"
STATE_BLOCKED_MISSING_DEP = "blocked_missing_dep"
STATE_BLOCKED_DUPLICATE = "blocked_duplicate"
STATE_INCOMPATIBLE = "incompatible"
STATE_SAFE_MODE_SKIPPED = "safe_mode_skipped"
STATE_INACTIVE = "inactive"
STATE_ACTIVATING = "activating"
STATE_ACTIVE = "active"
STATE_ERROR = "error"

PHASES = ("recover", "reconcile", "daemon")


@dataclass(frozen=True)
class NavContribution:
    path: str
    label: str
    icon: str = ""
    group: str = ""
    order: float = 100
    visible_when: str = ""  # capability FQN

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "label": self.label,
            "icon": self.icon,
            "group": self.group,
            "order": self.order,
            "visibleWhen": {"capability": self.visible_when} if self.visible_when else None,
        }


@dataclass(frozen=True)
class RouteContribution:
    path: str
    title: str
    keywords: tuple[str, ...] = ()
    mode: str = "component"
    component_export: str = "default"
    keep_alive: bool = False
    replaces: str = ""

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "title": self.title,
            "keywords": list(self.keywords),
            "mode": self.mode,
            "componentExport": self.component_export,
            "keepAlive": self.keep_alive,
            "replaces": self.replaces,
        }


@dataclass(frozen=True)
class SettingsTabContribution:
    id: str
    title: str
    icon: str = ""
    order: float = 100
    mode: str = "component"
    component_export: str = ""
    schema: dict | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "icon": self.icon,
            "order": self.order,
            "mode": self.mode,
            "componentExport": self.component_export,
            "schema": self.schema,
        }


@dataclass(frozen=True)
class SlotContribution:
    slot: str
    mode: str
    priority: float = 100
    entry_mode: str = "component"
    component_export: str = ""

    def to_dict(self) -> dict:
        return {
            "slot": self.slot,
            "mode": self.mode,
            "priority": self.priority,
            "entryMode": self.entry_mode,
            "componentExport": self.component_export,
        }


@dataclass(frozen=True)
class CapabilityContribution:
    object: str
    action: str
    title: str = ""
    description: str = ""
    dangerous: bool = False

    def to_dict(self) -> dict:
        return {
            "object": self.object,
            "action": self.action,
            "title": self.title,
            "description": self.description,
            "dangerous": self.dangerous,
        }


@dataclass
class PluginManifest:
    schema: int
    id: str
    name: str
    version: str
    api_version: str
    entries: dict
    activation: str = "startup"
    requires: dict = field(default_factory=dict)
    permissions: tuple[str, ...] = ()
    contributes: dict = field(default_factory=dict)
    package_dir: Path | None = None
    raw: dict = field(default_factory=dict)

    # ---------------------------------------------------------- 便捷访问
    @property
    def nav(self) -> list[NavContribution]:
        return list(self.contributes.get("nav", []))

    @property
    def routes(self) -> list[RouteContribution]:
        return list(self.contributes.get("routes", []))

    @property
    def settings_tabs(self) -> list[SettingsTabContribution]:
        return list(self.contributes.get("settingsTabs", []))

    @property
    def slots(self) -> list[SlotContribution]:
        return list(self.contributes.get("slots", []))

    @property
    def capabilities(self) -> list[CapabilityContribution]:
        return list(self.contributes.get("capabilities", []))

    @property
    def python_entry(self) -> str:
        return str(self.entries.get("python") or "")

    @property
    def web_entry(self) -> str:
        return str(self.entries.get("web") or "")

    @property
    def dir_name(self) -> str:
        """标准包目录名 `<id>@<version>`。"""
        return f"{self.id}@{self.version}"

    @property
    def api_major(self) -> str:
        return str(self.api_version).split(".")[0]

    def fqn(self, obj: str, action: str) -> str:
        return f"apphub:{self.id}:{obj}.{action}"

    def capability_fqns(self) -> set[str]:
        return {self.fqn(item.object, item.action) for item in self.capabilities}

    def plugin_requires(self) -> dict[str, str]:
        raw = self.requires.get("plugins") if isinstance(self.requires, dict) else None
        return dict(raw) if isinstance(raw, dict) else {}

    def to_public_dict(self) -> dict:
        return {
            "schema": self.schema,
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "apiVersion": self.api_version,
            "activation": self.activation,
            "entries": dict(self.entries),
            "requires": dict(self.requires),
            "permissions": list(self.permissions),
        }


__all__ = [name for name in dir() if not name.startswith("_")]
