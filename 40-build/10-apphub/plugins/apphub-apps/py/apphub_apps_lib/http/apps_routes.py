"""应用与部署的 HTTP 路由（`/api/apps` 槽，共 16 条）。

合并原 `console_http/apps.py` 的 10 条与 `console_http/deployments.py` 的 5 条（共 15 条），
并新增应用包操作 `/{app_id}/copy-package`（共 16 条）：
- 全部写相对路径，由插件入口 `ctx.register_router(router, prefix="/api/apps")` 绑定；
- 静态路径（`/import`、`/upload`、`/import-appbox*`）注册在 `/{app_id}` 之前，
  否则会被路径参数路由抢先匹配；
- 本层只做参数映射与传输转换，业务在 `apphub_apps_lib.apps.usecase`
  与 `apphub_apps_lib.deployments.usecase`。
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from apphub.plugin_sdk import (
    CODE_APP_INVALID,
    CODE_APP_NOT_FOUND,
    CODE_BAD_REQUEST,
    CODE_NOT_FOUND,
    AppError,
    envelope,
)

# 应用图标端点允许的图片类型与上限：与 /api/icon 的闸门保持同一口子，
# 避免这里变成任意文件读取器。
_IMAGE_TYPES = {
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
MAX_APP_ICON_BYTES = 2 * 1024 * 1024
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_SCHEME_PREFIX = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_EXE_FALLBACK_SUFFIXES = {".bat", ".cmd", ".ps1", ".lnk"}


def _has_unsafe_path_syntax(raw: str) -> bool:
    """路径是否是空串、UNC、远端协议或盘符相对路径。

    只放行「本地路径」进入后续的安装根包含性校验：
    - `\\\\server\\share` 与 `//server/share`（UNC / 网络共享）一律拒绝；
    - `http://` / `https://` / `file:` / `data:` 等带协议的引用一律拒绝；
    - Windows 绝对路径 `C:\\x` 不在这里拒绝，后面还要校验它确实落在安装根内；
      `C:x`（盘符相对路径，实际基准依赖进程 cwd）直接拒绝。
    """
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        return True
    normalized = text.replace("\\", "/")
    if normalized.startswith("//"):
        return True
    if _DRIVE_PREFIX.match(text):
        return len(text) == 2 or (len(text) > 2 and text[2] not in ("\\", "/"))
    return bool(_SCHEME_PREFIX.match(text))


def _is_within(path: Path, root: Path) -> bool:
    """规范化后的路径是否等于或位于安装根内（越界、symlink 外跳都会失败）。"""
    try:
        return path == root or root in path.parents
    except (OSError, ValueError):
        return False


def _install_root(install_path: str) -> Path | None:
    """把安装记录的 install_path 解析成只读的安装根目录。

    目录型安装（托管/引用）就是该目录；单文件安装（如引用一个 exe）取其所在目录，
    这样 exe 旁边的图片仍算安装根内，同时仍受包含性校验约束。
    """
    if _has_unsafe_path_syntax(install_path):
        return None
    try:
        path = Path(str(install_path).strip())
        if path.is_dir():
            return path.resolve(strict=True)
        if path.is_file():
            return path.resolve(strict=True).parent
    except (OSError, ValueError):
        return None
    return None


def _read_install_image(path: Path, image_file_bytes) -> tuple[bytes, str] | None:
    """读取安装根内的图片：扩展名、常规文件、大小上限三重闸门。

    优先走注入的 `image_file_bytes`（与 /api/icon 共用实现）；未注入时用同样口径的
    本地只读兜底，方便单独注册路由的测试与嵌入场景。
    """
    media_type = _IMAGE_TYPES.get(path.suffix.lower())
    if media_type is None:
        return None
    try:
        if not path.is_file() or path.stat().st_size > MAX_APP_ICON_BYTES:
            return None
    except OSError:
        return None
    if image_file_bytes is not None:
        try:
            found = image_file_bytes(str(path))
        except Exception:  # noqa: BLE001 - 读不到图片按「没有图标」处理
            return None
        if not found:
            return None
        try:
            payload, actual_type = found
        except (TypeError, ValueError):
            return None
        return bytes(payload), str(actual_type or media_type)
    try:
        return path.read_bytes(), media_type
    except OSError:
        return None


def _resolve_icon_image(
    raw: str, root: Path, image_file_bytes
) -> tuple[bytes, str] | None:
    """解析安装记录里的图片路径；只允许安装根内的普通图片文件。"""
    if _has_unsafe_path_syntax(raw):
        return None
    text = raw.strip()
    try:
        ref = Path(text)
        candidate = (
            ref
            if (ref.is_absolute() or text[:1] in ("/", "\\"))
            else (root / ref)
        )
        # strict=True 会跟随 symlink 后再判断：指向安装根外的链接过不了包含性校验。
        resolved = candidate.resolve(strict=True)
    except (OSError, ValueError):
        return None
    if not _is_within(resolved, root):
        return None
    return _read_install_image(resolved, image_file_bytes)


def _resolve_icon_exe(install: dict, root: Path) -> Path | None:
    """找出安装记录对应的实际 exe，仅用于读取其文件图标，绝不执行。"""
    install_path_raw = str(install.get("install_path") or "").strip()
    if install_path_raw and not _has_unsafe_path_syntax(install_path_raw):
        try:
            base = Path(install_path_raw).resolve(strict=True)
            if (
                base.is_file()
                and base.suffix.lower() == ".exe"
                and _is_within(base, root)
            ):
                return base
        except (OSError, ValueError):
            pass

    entry = str(install.get("entry") or "").strip()
    if not entry or _has_unsafe_path_syntax(entry):
        return None
    normalized = entry.replace("\\", "/")
    # 入口必须是安装根内的相对路径；绝对路径/盘符路径直接拒绝，防止借 entry 指向根外 exe。
    if normalized.startswith("/") or _DRIVE_PREFIX.match(normalized):
        return None
    try:
        candidate = (root / Path(*normalized.split("/"))).resolve(strict=False)
    except (OSError, ValueError):
        return None
    if not _is_within(candidate, root):
        return None
    suffix = candidate.suffix.lower()
    candidates: list[Path] = []
    if suffix == ".exe":
        candidates.append(candidate)
    elif suffix in _EXE_FALLBACK_SUFFIXES:
        # .bat/.cmd/.lnk 等启动器：优先取同目录同名的真实 exe（不扫描目录、不执行）。
        candidates.append(candidate.with_suffix(".exe"))
    for path in candidates:
        try:
            resolved = path.resolve(strict=True)
        except (OSError, ValueError):
            continue
        if (
            resolved.is_file()
            and resolved.suffix.lower() == ".exe"
            and _is_within(resolved, root)
        ):
            return resolved
    return None


def _image_response(payload: bytes, media_type: str, *, max_age: int) -> Response:
    headers = {
        "Cache-Control": f"private, max-age={max_age}",
        "X-Content-Type-Options": "nosniff",
    }
    if media_type == "image/svg+xml":
        headers["Content-Security-Policy"] = "script-src 'none'; style-src 'unsafe-inline'"
    return Response(content=payload, media_type=media_type, headers=headers)


def _icon_not_found(message: str) -> JSONResponse:
    """图标是二进制资源：找不到时给真正的 HTTP 404，正文仍保留统一 envelope。"""
    return JSONResponse(status_code=404, content=envelope(CODE_NOT_FOUND, message))


class ImportBody(BaseModel):
    path: str = ""
    kind: str = "reference"
    name: str | None = None
    version: str | None = None
    category: str | None = None
    description: str | None = None
    entry: str | None = None
    args: list[str] | None = None


class AppBoxPreviewBody(BaseModel):
    config_path: str | None = None


class AppBoxImportBody(BaseModel):
    config_path: str | None = None
    confirm: bool = False


class OpenBody(BaseModel):
    install_id: str | None = None
    target: str = "app"


class CopyPackageBody(BaseModel):
    install_id: str | None = None
    dest_dir: str = ""


class PatchBody(BaseModel):
    name: str | None = None
    category: str | None = None
    description: str | None = None
    icon: str | None = None


class AddDeploymentsBody(BaseModel):
    service_ids: list[str] = Field(default_factory=list)


class RemoveDeploymentBody(BaseModel):
    stop: bool = True


class UninstallBody(BaseModel):
    stop_services: bool = True
    remove_files: bool = True
    remove_user_data: bool = False


def _multipart_file(content_type: str, body: bytes) -> tuple[str, bytes]:
    """手写一个最小 multipart/form-data 解析器。

    项目没有引入 python-multipart 依赖，因此这里只提取 `name="file"` 的那一段；
    同时兼容原始 body + `X-Filename` 的简化上传方式。
    """
    boundary = ""
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("boundary="):
            boundary = part.split("=", 1)[1].strip().strip('"')
            break
    if not boundary:
        raise AppError(CODE_BAD_REQUEST, "multipart 请求缺少 boundary", field="file")
    delimiter = ("--" + boundary).encode("ascii", "replace")
    for segment in body.split(delimiter):
        if not segment or segment in (b"--\r\n", b"--", b"\r\n"):
            continue
        if segment.startswith(b"\r\n"):
            segment = segment[2:]
        if segment.endswith(b"\r\n"):
            segment = segment[:-2]
        header_blob, sep, payload = segment.partition(b"\r\n\r\n")
        if not sep:
            continue
        header_text = header_blob.decode("utf-8", "replace")
        disposition = ""
        for line in header_text.split("\r\n"):
            if line.lower().startswith("content-disposition:"):
                disposition = line.split(":", 1)[1]
                break
        if not disposition:
            continue
        is_file_part = "filename=" in disposition.lower()
        if 'name="file"' not in disposition and not is_file_part:
            continue
        filename = ""
        for token in disposition.split(";"):
            token = token.strip()
            if token.lower().startswith("filename*="):
                value = token.split("=", 1)[1].strip().strip('"')
                if "''" in value:
                    value = value.split("''", 1)[1]
                filename = unquote(value)
                break
            if token.lower().startswith("filename="):
                filename = token.split("=", 1)[1].strip().strip('"')
        return filename or "upload.bin", payload
    raise AppError(CODE_BAD_REQUEST, "multipart 请求里没有找到 file 字段", field="file")


def build_apps_router(
    apps_service,
    app_paths,
    deployment_service,
    *,
    image_file_bytes=None,
    icon_for_cmd=None,
    plugin_deploy_getter=None,
) -> APIRouter:
    """构造 `/api/apps` 槽的 APIRouter（16 条相对路径）。

    参数约定沿用组合根：`app_paths` 由入口传入以保持签名对齐（路由直接走
    `apps_service` 持有的同路径对象，不在入站层重复拼路径）。
    """
    _ = app_paths
    router = APIRouter()

    def call(action, *args, **kwargs):
        try:
            return action(*args, **kwargs)
        except ValueError as exc:
            raise AppError(CODE_BAD_REQUEST, str(exc), field="apps") from exc

    def call_deploy(action, *args, **kwargs):
        try:
            return action(*args, **kwargs)
        except ValueError as exc:
            raise AppError(CODE_BAD_REQUEST, str(exc)) from exc

    def _attach_plugin_deploy(install: dict) -> None:
        """给单个安装视图补 `plugin_deploy`（壳部署桥按 install_id 记录的最近结果）。"""
        if not isinstance(install, dict) or plugin_deploy_getter is None:
            return
        install_id = str(install.get("id") or "")
        if not install_id or install.get("plugin_deploy") is not None:
            return
        try:
            result = plugin_deploy_getter(install_id)
        except Exception:  # noqa: BLE001 - 旁路展示失败不能影响应用列表
            result = None
        if isinstance(result, dict):
            install["plugin_deploy"] = result

    def _merge_plugin_deploy(view: dict) -> dict:
        """把 `plugin_deploy` 合并进应用/安装响应（列表、详情、导入、切版本共用）。"""
        if not isinstance(view, dict) or plugin_deploy_getter is None:
            return view
        apps = view.get("apps")
        if isinstance(apps, list):
            for app in apps:
                _merge_plugin_deploy(app)
        installs = view.get("installs")
        if isinstance(installs, list):
            for install in installs:
                _attach_plugin_deploy(install)
        single_install = view.get("install")
        if isinstance(single_install, dict):
            _attach_plugin_deploy(single_install)
        nested_app = view.get("app")
        if isinstance(nested_app, dict):
            _merge_plugin_deploy(nested_app)
        return view

    # ---------------------------------------------------------- 静态路径优先
    @router.get("/")
    def list_apps(q: str = "", category: str = "", sort: str = "recent") -> dict:
        return envelope(
            data=_merge_plugin_deploy(
                call(apps_service.list_apps, q=q, category=category, sort=sort)
            )
        )

    @router.post("/import")
    def import_app(body: ImportBody) -> dict:
        payload = body.model_dump()
        return envelope(data=_merge_plugin_deploy(call(apps_service.import_app, payload)))

    @router.post("/upload")
    async def upload_app(request: Request) -> dict:
        content_type = str(request.headers.get("content-type") or "")
        # 上传闸门：按 Content-Length 预判 + 流式累计兜底，不能整包无上限读进内存。
        max_bytes = int(
            getattr(apps_service, "max_upload_bytes", 512 * 1024 * 1024)
            or (512 * 1024 * 1024)
        )
        raw_len = str(request.headers.get("content-length") or "")
        if raw_len.isdigit() and int(raw_len) > max_bytes + 1024 * 1024:
            raise AppError(
                CODE_APP_INVALID,
                f"上传文件超过上限（{max_bytes // (1024 * 1024)} MB）",
                field="file",
            )
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > max_bytes + 1024 * 1024:
                raise AppError(
                    CODE_APP_INVALID,
                    f"上传文件超过上限（{max_bytes // (1024 * 1024)} MB）",
                    field="file",
                )
            chunks.append(chunk)
        body = b"".join(chunks)
        if "multipart/form-data" in content_type.lower():
            filename, data = _multipart_file(content_type, body)
        else:
            raw_name = (
                request.headers.get("x-filename")
                or request.query_params.get("name")
                or "upload.bin"
            )
            filename = unquote(str(raw_name))
            data = body
        return envelope(data=call(apps_service.save_upload, filename, data))

    @router.post("/import-appbox/preview")
    def import_appbox_preview(body: AppBoxPreviewBody | None = None) -> dict:
        config_path = (body.config_path if body else "") or ""
        return envelope(data=call(apps_service.appbox_preview, config_path))

    @router.post("/import-appbox")
    def import_appbox(body: AppBoxImportBody) -> dict:
        return envelope(
            data=call(
                apps_service.appbox_import,
                body.config_path or "",
                confirm=bool(body.confirm),
            )
        )

    # ---------------------------------------------------------- 应用详情与图标
    @router.get("/{app_id}")
    def get_app(app_id: str) -> dict:
        return envelope(data=_merge_plugin_deploy(call(apps_service.get_app, app_id)))

    @router.get("/{app_id}/installs/{install_id}/icon")
    def get_install_icon(app_id: str, install_id: str) -> Response:
        """按安装记录读取应用自己的图标（只读本机，绝不执行程序）。

        顺序：
        1. 安装记录（或应用记录）里的图片路径：只允许安装根内的图片，
           拒绝 UNC、远端 URL、盘符相对路径与越界；
        2. 没有可用图片时，读实际入口 exe 自身的图标；
        3. 都拿不到返回 HTTP 404。

        应用 ID 与安装 ID 必须精确绑定：不会取第一个安装顶替，也不会跨应用取图标。
        """
        try:
            app_view = apps_service.get_app(app_id)
        except AppError as exc:
            if exc.code in (CODE_APP_NOT_FOUND, CODE_NOT_FOUND):
                return _icon_not_found(f"应用不存在：{app_id}")
            raise
        if not isinstance(app_view, dict) or str(app_view.get("id") or "") != app_id:
            return _icon_not_found(f"应用不存在：{app_id}")

        install = None
        for item in app_view.get("installs") or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("id") or "") != install_id:
                continue
            if str(item.get("app_id") or app_id) != app_id:
                break
            install = item
            break
        if install is None:
            return _icon_not_found(f"安装不存在：{app_id}/{install_id}")

        root = _install_root(str(install.get("install_path") or ""))
        if root is None:
            return _icon_not_found(f"安装目录不存在：{app_id}/{install_id}")

        icon_ref = (
            str(install.get("icon") or "").strip()
            or str(app_view.get("icon") or "").strip()
        )
        if icon_ref:
            found = _resolve_icon_image(icon_ref, root, image_file_bytes)
            if found is not None:
                payload, media_type = found
                return _image_response(payload, media_type, max_age=300)

        exe_path = _resolve_icon_exe(install, root)
        if exe_path is not None and icon_for_cmd is not None:
            try:
                data = icon_for_cmd(f'"{exe_path}"', str(root))
            except Exception:  # noqa: BLE001 - 取图标失败不能把资源请求变成 500
                data = None
            if data:
                return _image_response(bytes(data), "image/png", max_age=3600)

        return _icon_not_found(f"没有可用图标：{app_id}/{install_id}")

    # ---------------------------------------------------------- 打开 / 版本 / 元信息
    @router.post("/{app_id}/open")
    def open_app(app_id: str, body: OpenBody | None = None) -> dict:
        install_id = (body.install_id if body else "") or ""
        target = (body.target if body else "") or "app"
        return envelope(data=call(apps_service.open_app, app_id, install_id, target=target))

    @router.post("/{app_id}/copy-package")
    def copy_package(app_id: str, body: CopyPackageBody) -> dict:
        return envelope(
            data=call(
                apps_service.copy_package,
                app_id,
                body.install_id or "",
                body.dest_dir,
            )
        )

    @router.post("/{app_id}/versions/{install_id}/activate")
    def activate_version(app_id: str, install_id: str) -> dict:
        return envelope(data=_merge_plugin_deploy(call(apps_service.activate_version, app_id, install_id)))

    @router.patch("/{app_id}")
    def patch_app(app_id: str, body: PatchBody) -> dict:
        payload = body.model_dump(exclude_unset=True)
        return envelope(data=call(apps_service.patch_app, app_id, payload))

    # ---------------------------------------------------------- 部署与卸载（原 deployments.py 5 条）
    @router.get("/{app_id}/versions/{install_id}/deployments")
    def get_deployments(app_id: str, install_id: str) -> dict:
        return envelope(data=call_deploy(deployment_service.preview, app_id, install_id))

    @router.post("/{app_id}/versions/{install_id}/deployments")
    def add_deployments(
        app_id: str, install_id: str, body: AddDeploymentsBody
    ) -> dict:
        return envelope(
            data=call_deploy(
                deployment_service.add, app_id, install_id, body.service_ids
            )
        )

    @router.delete("/{app_id}/versions/{install_id}/deployments/{bundle_service_id}")
    def remove_deployment(
        app_id: str,
        install_id: str,
        bundle_service_id: str,
        body: RemoveDeploymentBody | None = None,
    ) -> dict:
        stop = body.stop if body is not None else True
        return envelope(
            data=call_deploy(
                deployment_service.remove,
                app_id,
                install_id,
                bundle_service_id,
                stop=stop,
            )
        )

    @router.get("/{app_id}/versions/{install_id}/uninstall-preview")
    def get_uninstall_preview(app_id: str, install_id: str) -> dict:
        return envelope(
            data=call_deploy(deployment_service.uninstall_preview, app_id, install_id)
        )

    @router.post("/{app_id}/versions/{install_id}/uninstall")
    def uninstall(app_id: str, install_id: str, body: UninstallBody | None = None) -> dict:
        actual = body or UninstallBody()
        return envelope(
            data=call_deploy(
                deployment_service.uninstall,
                app_id,
                install_id,
                stop_services=actual.stop_services,
                remove_files=actual.remove_files,
                remove_user_data=actual.remove_user_data,
            )
        )

    return router


__all__ = ["build_apps_router"]
