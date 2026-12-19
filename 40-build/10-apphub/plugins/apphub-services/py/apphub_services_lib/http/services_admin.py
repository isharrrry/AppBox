"""条目管理（增删改、图例、导出导入、自动识别）的 HTTP 路由。

路由挂载前缀是 `/api/admin/services`（而不是 `/api/services/admin`：后者会被
`/api/services/{service_id}` 先吃掉，永远匹配不到）。本文件对外只暴露
`build_admin_router(...)`，返回一个 APIRouter，内部全部写相对路径，由插件入口
通过 `ctx.register_router(router, prefix="/api/admin/services")` 绑定。

这一层只做传输映射：校验与合并全在 `ServiceStore`，`ValueError` 一律转 6014。
写操作落盘后会**当场重装清单**（`applied()` → `Supervisor.reload_config`），所以
`restart_required` 正常是 False，下一次起停就用新定义。只有两种情况才是 True：
后端没装重载能力，或者重装本身失败了（带 `reload_error`）——那时文件其实已经
保存成功，不能反过来报「保存失败」。

自动识别（`/detect`、`/pick`）也挂在这里：它读写的是「同一条条目的定义」，
放到别的文件里会让「条目从哪来」散成两处。
"""

import base64
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from apphub.plugin_sdk import (
    CODE_BAD_REQUEST,
    CODE_BAD_SERVICE,
    CODE_NOT_FOUND,
    AppError,
    envelope,
)

from ..services.entry_detect import detect_entry


class ImportBody(BaseModel):
    payload: dict = Field(default_factory=dict)
    mode: str = "merge"


class LegendBody(BaseModel):
    title: str = ""
    image_data: str = ""


class DetectBody(BaseModel):
    """自动识别：给一个本机路径，回条目草稿。"""

    path: str = ""
    group: str = "导入的条目"


class PickBody(BaseModel):
    """弹系统选择框：`kind` 只认 `file` / `dir`。"""

    kind: str = "file"


# 同一时刻只允许一个原生选择框。两个运维同时点「选择文件…」会弹出两个
# 置顶的模态框叠在一起，谁也点不到谁；而且两个都会阻塞一个线程池线程最多 180 秒。
# 每次 build_admin_router 新建一把锁（随插件实例隔离，reload 后不共享旧锁状态）。


def build_admin_router(
    store,
    supervisor,
    repo_root=None,
    reload_config=None,
    icon_for_cmd=None,
    pick_path=None,
) -> APIRouter:
    """构造条目管理路由（相对路径，由调用方绑定 `/api/admin/services` 前缀）。

    store: ServiceStore 实例
    supervisor: 现有 Supervisor（读运行态 + 写入后重装清单）
    repo_root: 仓库根（自动识别把 `cwd` 写成相对它；None = 取清单里的）
    reload_config: 无参可调用，返回重新加载后的 ConsoleConfig。给了就代表支持
        热重载：每次写入后立刻重装，界面改完马上能按新定义起停。不给则退回
        「必须重启控制台」的旧行为。
    icon_for_cmd / pick_path: 壳平台门面注入的两个基础设施回调（可缺省）。
    """

    router = APIRouter()
    pick_lock = threading.Lock()

    def _icon_preview(path: str) -> str:
        """可执行文件的图标 → data URI，给「保存前先看一眼」用。

        只对 `.exe` 做：脚本的图标是解释器（python / node）的图标，认不出这个条目是谁。
        预览值**不写进草稿的 `icon` 字段**——data URI 有几 KB，塞进清单文件不合适，
        真正落库的图标来源应该是路径或内置键。
        """
        if Path(str(path or "")).suffix.lower() != ".exe":
            return ""
        if icon_for_cmd is None:
            return ""
        try:
            # 必须加引号：`icon_for_cmd` 走 `shlex` 按空格切命令，
            # 裸传 `C:\Program Files\...` 会被切成两段而解析不出程序。
            data = icon_for_cmd(f'"{path}"')
        except Exception:  # noqa: BLE001 - 取图标失败只是没有预览
            return ""
        if not data:
            return ""
        return "data:image/png;base64," + base64.b64encode(data).decode("ascii")

    def applied(result: dict) -> dict:
        """写入落盘后，立即把新清单装进 Supervisor。

        **重载失败不能把「已保存」说成「保存失败」**——文件已经落盘了，说失败
        会让用户以为白改一遍，于是反复保存。所以写入结果照旧返回，另附
        `restart_required` 与失败原因，由界面决定怎么提示。
        """
        if reload_config is None:
            return {**result, "restart_required": True}
        try:
            report = supervisor.reload_config(reload_config())
        except Exception as exc:  # noqa: BLE001 - 写入已成功，重载失败只能降级
            return {
                **result,
                "restart_required": True,
                "reload_error": f"重新加载清单失败：{exc}；重启控制台后才生效",
            }
        return {**result, "restart_required": False, "reloaded": report}

    def call(action, *args, **kwargs):
        try:
            return action(*args, **kwargs)
        except FileNotFoundError as exc:
            raise AppError(CODE_NOT_FOUND, str(exc), field="legend") from exc
        except ValueError as exc:
            raise AppError(CODE_BAD_SERVICE, str(exc), field="service") from exc

    def root_dir() -> Path:
        if repo_root is not None:
            return Path(repo_root)
        return Path(str(supervisor.catalog().get("repo_root") or "."))

    def taken_ids() -> set[str]:
        """已经占用的条目 id；id 避重一定要基于**合并后**的清单，否则会撞上本地覆盖。"""
        try:
            snapshot = store.snapshot()
        except Exception:  # noqa: BLE001 - 读不到就当没有，最坏是 name 冲突后前端报 6014
            return set()
        taken = {str(item.get("id")) for item in snapshot.get("services") or ()}
        # `deleted` 里的 id 已从 services 剔掉，但 `create()` 对「基线里的 id」仍无条件拒绝，
        # 所以避重必须把它们也算上：否则识别出的 id 会撞在一个界面上根本看不见的条目上，
        # 保存时才报 6014，用户完全无从解释。
        taken |= {str(item).strip() for item in snapshot.get("deleted") or () if str(item).strip()}
        return taken

    def unique_id(base: str, taken: set[str]) -> str:
        """给一个未被占用的 id：冲突就加 `-2`、`-3`…

        不静默覆盖已有条目：那会「识别一次就把别人的配置改掉」，比起让人改个名字严重得多。
        """
        stem = (base or "svc").strip() or "svc"
        if stem not in taken:
            return stem
        for index in range(2, 100):
            candidate = f"{stem}-{index}"
            if candidate not in taken:
                return candidate
        return f"{stem}-{len(taken) + 1}"

    def runtime_by_id() -> dict:
        """运行态只读；探针自己出错不该把条目管理整页打挂，降级成「没有运行态」。"""
        try:
            catalog = supervisor.catalog()
        except Exception:  # noqa: BLE001 - 读运行态失败不影响条目本身
            return {}
        result = {}
        for item in catalog.get("services") or ():
            result[str(item.get("id"))] = {
                "status": item.get("status"),
                "pid": item.get("pid"),
                "mode": item.get("mode"),
                "mode_label": item.get("mode_label"),
                "ready": item.get("ready"),
            }
        return result

    # ------------------------------------------------------------- 读取

    @router.get("/")
    def list_entries() -> dict:
        """条目一览：生效清单（基线 + 本地改动合并）+ 基线/本地/被删三份明细。"""
        snap = call(store.snapshot)
        runtime = runtime_by_id()
        services = []
        for entry in snap["services"]:
            item = dict(entry)
            item["runtime"] = runtime.get(entry["id"])
            services.append(item)
        return envelope(
            data={
                "services": services,
                "baseline": snap["baseline"],
                "local": snap["local"],
                "baseline_count": snap["baseline_count"],
                "local_count": snap["local_count"],
                "deleted": snap["deleted"],
                "deleted_count": snap["deleted_count"],
                "restart_required": False,
            }
        )

    @router.post("/")
    def create_entry(body: dict = Body(...)) -> dict:
        result = call(store.create, body)
        return envelope(data=applied(result))

    # 静态路径必须注册在 `/{service_id}` 之前：Starlette 按注册顺序匹配，
    # 否则 `/export`、`/import`、`/detect`、`/pick` 会被参数路由先吃掉。
    @router.get("/export")
    def export_entries(group: str = "") -> JSONResponse:
        """导出 JSON。挂 `Content-Disposition` 便于直接下载；内容仍是 envelope，
        `data` 就是导入时该放进 `payload` 的那份。"""
        payload = call(store.export_payload, group=group)
        stamp = datetime.now().strftime("%Y%m%d")
        name = f"apphub-services-{group or 'all'}-{stamp}.json"
        return JSONResponse(
            content=envelope(data=payload),
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
        )

    @router.post("/import")
    def import_entries(body: ImportBody) -> dict:
        result = call(store.import_payload, body.payload, mode=body.mode)
        return envelope(data=applied(result))

    @router.post("/detect")
    def detect_entry_path(body: DetectBody) -> dict:
        """给一个本机路径，回一条条目草稿（含「这个值从哪读出来的」逐条依据）。

        `ok=False` 也回 `code=0`：**「识别不出来」是正常结果**，不是服务端故障。
        界面据此把 `warnings` 原样显示，而不是弹一个红色错误。
        """
        try:
            result = detect_entry(body.path, repo_root=root_dir(), group=body.group)
        except OSError as exc:
            raise AppError(CODE_BAD_SERVICE, f"识别失败：{exc}", field="path") from exc
        draft = result.get("draft")
        if isinstance(draft, dict):
            # id 避重：识别出来的名字可能与现有条目撞车，撞了就加后缀而不是覆盖。
            suggested = str(draft.get("id") or "").strip()
            resolved = unique_id(suggested, taken_ids())
            draft["id"] = resolved
            if not suggested:
                # 纯中文文件名让 `_suggest_id` 只能回空串，这里兜成 `svc`。
                # 提示必须跟着实际填进去的值走，否则用户看到「需要你手动填」
                # 却已经在框里看到 svc，反而不知道该不该改。
                result.setdefault("warnings", []).append(
                    f"文件名里没有能用的英文字母，id 先填成 {resolved}，建议改成有意义的名字"
                )
        result["icon_preview"] = _icon_preview(result.get("path") or "")
        return envelope(data=result)

    @router.post("/pick")
    def pick_local_path(body: PickBody) -> dict:
        """弹系统原生的选择文件 / 选择文件夹对话框，回所选路径。

        浏览器拿不到拖入文件的完整路径（安全限制），所以「选一个 exe」这条需求
        只能由本机后端弹框。它会阻塞到用户选完或超时（最长 3 分钟），
        前端调用时要把超时放宽到比它更长。

        并发闸用非阻塞获取：已经有一个框开着时立刻回信，而不是排第二个。
        「已经开着」不是错误，是**如实告诉用户那边还没关**。
        """
        if not pick_lock.acquire(blocking=False):
            return envelope(
                data={
                    "path": "",
                    "cancelled": False,
                    "reason": "已经有一个选择框开着，请先在那边选完或取消，再点这里",
                }
            )
        try:
            if pick_path is None:
                raise AppError(CODE_BAD_REQUEST, "文件选择器未装配（检查组合根）", field="pick")
            return envelope(data=pick_path(body.kind))
        finally:
            pick_lock.release()

    @router.put("/{service_id}")
    def update_entry(service_id: str, body: dict = Body(...)) -> dict:
        result = call(store.update, service_id, body)
        return envelope(data=applied(result))

    @router.delete("/{service_id}")
    def delete_entry(service_id: str) -> dict:
        result = call(store.delete, service_id)
        return envelope(data=applied(result))

    @router.post("/{service_id}/legend")
    def add_legend(service_id: str, body: LegendBody) -> dict:
        result = call(store.add_legend, service_id, body.model_dump())
        return envelope(data=applied(result))

    @router.delete("/{service_id}/legend/{index}")
    def remove_legend(service_id: str, index: int) -> dict:
        result = call(store.delete_legend, service_id, index)
        return envelope(data=applied(result))

    return router


__all__ = ["build_admin_router"]
