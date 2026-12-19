"""应用包内插件声明的薄封装（复用 `apphub.plugin_sdk.detect_plugin_bundles`）。

壳的 `PluginPackageBridge` 与 `apphub-apps` 必须用同一份识别规则（计划 §5.2），
否则会出现「应用页说有插件、壳不部署」或反过来的口径漂移。本模块只做两件事：
1. 把内核返回的 `BundlePluginSpec` 转成可 JSON 序列化的字典（`source_dir` 是 Path，
   只保留相对路径与清单摘要，不把本机绝对路径带到 HTTP 响应里）；
2. 提供 `inspect_install_row`，把安装记录里的 `install_path` 交给同一识别器。
"""

from __future__ import annotations

from pathlib import Path

from apphub.plugin_sdk import CODE_PLUGIN_PACKAGE, AppError, detect_plugin_bundles


def detect_bundle_plugins(root: Path) -> dict:
    """识别包内声明的插件；返回 `{source, plugins: [dict...]}`。

    口径完全继承内核：
    - `apphub.yaml`/`yml` 语法错误、两文件并存 → `AppError(6021)`；
    - `plugins` 声明结构错误 / 路径越界 / 清单非法 → `AppError(6033)`；
    - 普通 zip（无 yaml、根 manifest 无 `format: "apphub-plugin"`）→ 空列表。
    """
    try:
        info = detect_plugin_bundles(Path(root))
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001 - 非业务异常统一按包结构错误报 6033
        raise AppError(CODE_PLUGIN_PACKAGE, f"识别应用包内插件失败：{exc}", field="plugins") from exc
    plugins = info.get("plugins") or []
    return {
        "source": str(info.get("source") or "none"),
        "plugins": [spec.to_dict() for spec in plugins],
    }


def inspect_install_row(row: dict | None) -> dict:
    """按安装记录的 `install_path` 做只读检测；目录不存在/无路径返回空结果。

    声明损坏时让 `AppError` 原样上抛，调用方（壳桥/插件）自行决定是展示错误还是忽略。
    """
    raw_path = str((row or {}).get("install_path") or "").strip() if isinstance(row, dict) else ""
    if not raw_path:
        return {"source": "none", "plugins": []}
    root = Path(raw_path)
    if not root.is_dir():
        return {"source": "none", "plugins": []}
    try:
        return detect_bundle_plugins(root)
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001 - 非业务异常统一按包结构错误报 6033
        raise AppError(CODE_PLUGIN_PACKAGE, f"识别应用包内插件失败：{exc}", field="plugins") from exc


__all__ = ["detect_bundle_plugins", "inspect_install_row"]
