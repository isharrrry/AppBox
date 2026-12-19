"""应用和仓库插件的 20 个 capability（附录 B 的 19 个 + `repo.unlocked`）。

参数名与调用语义沿用原 `mcp/tools.py`（工具层只做参数整理，业务规则仍在各用例）：
- 19 个 capability 的 `object`/`action`/`dangerous` 严格对齐附录 B；
- 额外注册 `apphub:apphub-apps:repo.unlocked`（返回严格布尔），供 nav 的
  `visibleWhen` 求值（壳后端只在结果为 `True` 时显示「仓库」导航）；
- 原 `list_apps` 里直接查询 `apps` 表的兜底已删除：本插件内始终有
  `AppService`，能力不允许绕过用例层直接读表。
"""

from __future__ import annotations

from typing import Any, Callable

from apphub.plugin_sdk import (
    CODE_APP_NOT_FOUND,
    CODE_BAD_REQUEST,
    CODE_PLUGIN_NOT_ENABLED,
    AppError,
)

Handler = Callable[[dict[str, Any]], Any]


def _required(args: dict[str, Any], key: str) -> Any:
    value = args.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise AppError(CODE_BAD_REQUEST, f"缺少参数 {key}", field=key)
    return value


def _call_first(obj: Any, names: tuple[str, ...], *args: Any, **kwargs: Any) -> Any:
    for name in names:
        fn = getattr(obj, name, None)
        if callable(fn):
            return fn(*args, **kwargs)
    raise AppError(
        CODE_BAD_REQUEST,
        f"依赖对象缺少方法：{' / '.join(names)}",
        field=names[0],
    )


def _call_with_filters(obj: Any, names: tuple[str, ...], filters: dict[str, Any]) -> Any:
    """带筛选参数调用；若方法不接受这些关键字参数，退回无参调用。"""
    for name in names:
        fn = getattr(obj, name, None)
        if not callable(fn):
            continue
        if filters:
            try:
                return fn(**filters)
            except TypeError:
                return fn()
        return fn()
    raise AppError(
        CODE_BAD_REQUEST,
        f"依赖对象缺少方法：{' / '.join(names)}",
        field=names[0],
    )


def build_capabilities(
    *,
    apps: Any,
    repositories: Any,
    transfers: Any,
    deployments: Any,
    publishing: Any,
    plugin_bridge: Any = None,
) -> list[tuple[dict[str, Any], Handler]]:
    """构造 `[(definition, handler), ...]`，由插件入口逐条 `ctx.register_capability`。"""

    # ------------------------------------------------------------ 应用
    def cap_app_list(args: dict[str, Any]) -> Any:
        filters = {
            key: args[key]
            for key in ("q", "category")
            if args.get(key) not in (None, "")
        }
        data = _call_with_filters(apps, ("list_apps", "list"), filters)
        if isinstance(data, dict):
            return data
        return {"apps": list(data or [])}

    def cap_app_import(args: dict[str, Any]) -> Any:
        payload: dict[str, Any] = {"path": str(_required(args, "path"))}
        for key in (
            "kind",
            "name",
            "version",
            "category",
            "description",
            "entry",
            "args",
        ):
            if args.get(key) is not None:
                payload[key] = args[key]
        return _call_first(
            apps, ("import_local", "import_app", "import_local_app"), payload
        )

    def cap_app_open(args: dict[str, Any]) -> Any:
        app_id = str(_required(args, "app_id"))
        install_id = args.get("install_id")
        fn = None
        for name in ("open_app", "open"):
            candidate = getattr(apps, name, None)
            if callable(candidate):
                fn = candidate
                break
        if fn is None:
            raise AppError(
                CODE_BAD_REQUEST,
                "依赖对象缺少方法：open_app / open",
                field="apps",
            )
        if install_id:
            return fn(app_id, install_id)
        return fn(app_id)

    def cap_app_remove_install(args: dict[str, Any]) -> Any:
        app_id = str(_required(args, "app_id"))
        install_id = str(_required(args, "install_id"))
        fn = getattr(apps, "remove_install", None)
        if callable(fn):
            return fn(app_id, install_id)
        # AppService 本身不持有卸载（卸载跨应用/部署两域），统一走部署用例。
        return _call_first(
            deployments,
            ("uninstall",),
            app_id,
            install_id,
            stop_services=bool(args.get("stop_services", True)),
            remove_files=bool(args.get("remove_files", True)),
            remove_user_data=bool(args.get("remove_user_data", False)),
        )

    # ------------------------------------------------------------ 仓库
    def cap_repo_get_settings(_args: dict[str, Any]) -> Any:
        return _call_first(
            repositories, ("get_settings", "settings", "get_repository_settings")
        )

    def cap_repo_list(args: dict[str, Any]) -> Any:
        filters = {
            key: args[key]
            for key in (
                "q",
                "category",
                "source_id",
                "page",
                "page_size",
                "refresh",
                "grouped",
            )
            if args.get(key) is not None
        }
        return _call_with_filters(
            repositories, ("list_catalog", "catalog", "list_repositories"), filters
        )

    def cap_repo_add_item(args: dict[str, Any]) -> Any:
        payload = {
            key: _required(args, key)
            for key in ("source_id", "app_key", "version", "download_url")
        }
        for key in (
            "name",
            "category",
            "description",
            "init_file",
            "digest",
            "size_text",
        ):
            if args.get(key) is not None:
                payload[key] = args[key]
        return _call_first(repositories, ("add_manual_item",), payload)

    def cap_repo_remove_item(args: dict[str, Any]) -> Any:
        payload = {
            k: _required(args, k) for k in ("source_id", "app_key", "version")
        }
        return _call_first(repositories, ("remove_manual_item",), payload)

    def cap_repo_refresh(args: dict[str, Any]) -> Any:
        source_id = args.get("source_id")
        for name in ("refresh_catalog", "refresh"):
            fn = getattr(repositories, name, None)
            if callable(fn):
                if source_id:
                    return fn(source_id)
                return fn()
        raise AppError(
            CODE_BAD_REQUEST,
            "依赖对象缺少方法：refresh_catalog / refresh",
            field="repositories",
        )

    def cap_repo_unlocked(_args: dict[str, Any]) -> bool:
        """供 nav.visibleWhen 求值：必须返回严格 JSON 布尔值。"""
        fn = getattr(repositories, "get_settings", None)
        if not callable(fn):
            fn = getattr(repositories, "settings", None)
        if not callable(fn):
            return False
        data = fn() or {}
        if not isinstance(data, dict):
            return False
        return bool(data.get("unlocked"))

    # ------------------------------------------------------------ 插件包部署
    def cap_app_deploy_bundled_plugins(args: dict[str, Any]) -> Any:
        """识别指定应用安装包内的插件声明并部署（含状态与可重试错误）。"""
        install_id = str(_required(args, "install_id"))
        app_id = str(args.get("app_id") or "").strip()
        lookup = getattr(apps, "get_install", None)
        row = lookup(install_id, app_id) if callable(lookup) else None
        if row is None:
            raise AppError(
                CODE_APP_NOT_FOUND,
                f"找不到应用安装记录：{install_id}",
                field="install_id",
            )
        if plugin_bridge is None:
            raise AppError(CODE_PLUGIN_NOT_ENABLED, "插件包部署桥不可用（壳内核未提供该服务）")
        # 手动「重试部署 / 确认并启用」是用户显式动作：即使全局偏好关了自动部署，也应真正执行部署。
        return plugin_bridge.deploy_from_install(row, {"deploy": True})

    # ------------------------------------------------------------ 传输
    def cap_transfer_start(args: dict[str, Any]) -> Any:
        payload: dict[str, Any] = {
            "source_id": _required(args, "source_id"),
            "app_key": _required(args, "app_key"),
            "version": _required(args, "version"),
        }
        for key in ("name", "url", "init_file", "item_type", "digest", "size_bytes"):
            if args.get(key) is not None:
                payload[key] = args[key]
        return _call_first(
            transfers, ("start_download", "download", "create_download"), payload
        )

    def cap_transfer_list(_args: dict[str, Any]) -> Any:
        return _call_first(transfers, ("list_transfers", "list"))

    def cap_transfer_action(args: dict[str, Any]) -> Any:
        transfer_id = str(_required(args, "transfer_id"))
        action = str(_required(args, "action")).strip().lower()
        if action not in ("pause", "resume", "cancel", "cleanup"):
            raise AppError(
                CODE_BAD_REQUEST,
                f"不支持的传输动作：{action}（可用：pause/resume/cancel/cleanup）",
                field="action",
            )
        generic = getattr(transfers, "transfer_action", None)
        if callable(generic):
            return generic(transfer_id, action)
        direct = getattr(transfers, action, None)
        if callable(direct):
            return direct(transfer_id)
        raise AppError(
            CODE_BAD_REQUEST,
            "依赖对象缺少方法：transfer_action 或对应动作方法",
            field="transfers",
        )

    def cap_transfer_clear(args: dict[str, Any]) -> Any:
        raw_ids = _required(args, "ids")
        if not isinstance(raw_ids, list):
            raise AppError(
                CODE_BAD_REQUEST, "缺少参数 ids（字符串数组）", field="ids"
            )
        return _call_first(
            transfers,
            ("clear_transfers", "clear_transfer_history", "clear_history"),
            raw_ids,
        )

    # ------------------------------------------------------------ 部署
    def cap_deploy_preview(args: dict[str, Any]) -> Any:
        app_id = str(_required(args, "app_id"))
        install_id = str(_required(args, "install_id"))
        return _call_first(
            deployments,
            ("preview", "deployments", "deployment_preview"),
            app_id,
            install_id,
        )

    def cap_deploy_add(args: dict[str, Any]) -> Any:
        app_id = str(_required(args, "app_id"))
        install_id = str(_required(args, "install_id"))
        service_ids = args.get("service_ids")
        if not isinstance(service_ids, list) or not service_ids:
            raise AppError(
                CODE_BAD_REQUEST,
                "缺少参数 service_ids（非空数组）",
                field="service_ids",
            )
        return _call_first(
            deployments, ("add", "add_deployments"), app_id, install_id, service_ids
        )

    def cap_deploy_remove(args: dict[str, Any]) -> Any:
        app_id = str(_required(args, "app_id"))
        install_id = str(_required(args, "install_id"))
        bundle_service_id = str(_required(args, "bundle_service_id"))
        return _call_first(
            deployments,
            ("remove", "remove_deployment"),
            app_id,
            install_id,
            bundle_service_id,
            stop=bool(args.get("stop", True)),
        )

    # ------------------------------------------------------------ 发布
    def cap_publish_status(_args: dict[str, Any]) -> Any:
        return _call_first(publishing, ("status", "get_status"))

    def cap_publish_install(args: dict[str, Any]) -> Any:
        install_id = str(_required(args, "install_id"))
        source_id = args.get("source_id")
        if source_id:
            return _call_first(publishing, ("push",), install_id, str(source_id))
        return _call_first(
            publishing,
            ("create_snapshot", "publish"),
            install_id,
            name=args.get("name"),
            version=args.get("version"),
            visible=bool(args.get("visible", True)),
        )

    def cap_publish_create_share(args: dict[str, Any]) -> Any:
        kwargs: dict[str, Any] = {
            "label": str(args.get("label") or ""),
            "permission": str(args.get("permission") or "read"),
            "scopes": args.get("scopes"),
            "expires_in_s": args.get("expires_in_s"),
        }
        # 原 MCP 工具没有 public_url 参数；调用方显式给出时一并透传。
        if args.get("public_url") is not None:
            kwargs["public_url"] = args.get("public_url")
        return _call_first(publishing, ("create_share",), **kwargs)

    # ------------------------------------------------------------ 清单
    return [
        (
            {
                "object": "app",
                "action": "list",
                "title": "列出应用",
                "description": "列出本机应用与安装版本",
                "dangerous": False,
            },
            cap_app_list,
        ),
        (
            {
                "object": "app",
                "action": "import",
                "title": "导入本机应用",
                "description": "导入本机路径的应用（引用或复制）",
                "dangerous": False,
            },
            cap_app_import,
        ),
        (
            {
                "object": "app",
                "action": "open",
                "title": "打开应用",
                "description": "打开应用（在宿主机启动进程/文件/网址）",
                "dangerous": True,
            },
            cap_app_open,
        ),
        (
            {
                "object": "app",
                "action": "remove-install",
                "title": "移除应用安装",
                "description": "卸载/移除一个应用安装版本（默认保留用户数据）",
                "dangerous": True,
            },
            cap_app_remove_install,
        ),
        (
            {
                "object": "repo",
                "action": "get-settings",
                "title": "查看仓库设置",
                "description": "查看仓库源与资源服务设置",
                "dangerous": False,
            },
            cap_repo_get_settings,
        ),
        (
            {
                "object": "repo",
                "action": "list",
                "title": "查看仓库目录",
                "description": "查看仓库目录（可筛选/刷新）",
                "dangerous": False,
            },
            cap_repo_list,
        ),
        (
            {
                "object": "repo",
                "action": "add-item",
                "title": "手动登记仓库条目",
                "description": "手动登记所选仓库同源的 ZIP 直链",
                "dangerous": False,
            },
            cap_repo_add_item,
        ),
        (
            {
                "object": "repo",
                "action": "remove-item",
                "title": "移除仓库条目",
                "description": "移除本机手动登记的仓库条目，保留安装文件",
                "dangerous": True,
            },
            cap_repo_remove_item,
        ),
        (
            {
                "object": "repo",
                "action": "refresh",
                "title": "刷新仓库目录",
                "description": "刷新仓库目录缓存",
                "dangerous": False,
            },
            cap_repo_refresh,
        ),
        (
            {
                "object": "transfer",
                "action": "start",
                "title": "开始下载",
                "description": "开始下载仓库条目",
                "dangerous": False,
            },
            cap_transfer_start,
        ),
        (
            {
                "object": "transfer",
                "action": "list",
                "title": "列出传输任务",
                "description": "列出下载/上传任务",
                "dangerous": False,
            },
            cap_transfer_list,
        ),
        (
            {
                "object": "transfer",
                "action": "action",
                "title": "传输任务动作",
                "description": "对传输任务执行 pause/resume/cancel/cleanup",
                "dangerous": False,
            },
            cap_transfer_action,
        ),
        (
            {
                "object": "transfer",
                "action": "clear",
                "title": "清理传输历史",
                "description": "按任务 id 清理已结束（completed/canceled）的传输历史记录，不动安装与文件",
                "dangerous": True,
            },
            cap_transfer_clear,
        ),
        (
            {
                "object": "deploy",
                "action": "preview",
                "title": "预览部署",
                "description": "预览安装版本的 apphub.yaml 服务清单与冲突",
                "dangerous": False,
            },
            cap_deploy_preview,
        ),
        (
            {
                "object": "deploy",
                "action": "add",
                "title": "加入部署",
                "description": "把选中的包内服务加入服务目录",
                "dangerous": False,
            },
            cap_deploy_add,
        ),
        (
            {
                "object": "deploy",
                "action": "remove",
                "title": "移除部署",
                "description": "解绑包内服务（默认先停止运行中进程）",
                "dangerous": True,
            },
            cap_deploy_remove,
        ),
        (
            {
                "object": "publish",
                "action": "status",
                "title": "查看发布状态",
                "description": "查看发布项、分享凭证与资源服务状态",
                "dangerous": False,
            },
            cap_publish_status,
        ),
        (
            {
                "object": "publish",
                "action": "install",
                "title": "发布安装版本",
                "description": "为安装版本生成发布快照；给 source_id 时推送到该资源源",
                "dangerous": False,
            },
            cap_publish_install,
        ),
        (
            {
                "object": "publish",
                "action": "create-share",
                "title": "创建分享凭证",
                "description": "签发资源服务分享凭证（明文 token 仅返回一次）",
                "dangerous": True,
            },
            cap_publish_create_share,
        ),
        (
            {
                "object": "repo",
                "action": "unlocked",
                "title": "仓库是否解锁",
                "description": "仓库是否处于解锁可用状态（供导航可见性求值）",
                "dangerous": False,
            },
            cap_repo_unlocked,
        ),
        (
            {
                "object": "app",
                "action": "deploy-bundled-plugins",
                "title": "部署包内插件",
                "description": "识别应用安装包内声明的 apphub 插件并部署启用（返回部署状态与可重试错误）",
                "dangerous": False,
            },
            cap_app_deploy_bundled_plugins,
        ),
    ]


__all__ = ["build_capabilities"]
