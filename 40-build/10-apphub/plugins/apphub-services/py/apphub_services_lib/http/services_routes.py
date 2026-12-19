"""服务和进程插件的 HTTP 路由（§4.6 的 7 个官方槽前缀、共 26 条）。

每个前缀对应一个独立的 `APIRouter`，router 内一律写相对路径（根是 `"/"`），
由插件入口 `ctx.register_router(router, prefix=...)` 分别绑定。壳的
`SlotPrefixRoute` 会把完整路径按构造 C 拼好再逐条匹配，所以无尾斜杠的
`/api/services` 也能直接命中 `"/"`，不会触发 307。

本层只做参数校验与传输映射，起停判断全在 `application/supervisor/usecase.py`
（已随插件迁入 `..supervisor.usecase`）。
"""

from fastapi import APIRouter
from fastapi.responses import Response
from pydantic import BaseModel

from apphub.plugin_sdk import CODE_BAD_SERVICE, CODE_NOT_FOUND, AppError, envelope

from .services_admin import build_admin_router


class StartBody(BaseModel):
    mode: str | None = None
    force: bool = False


class ModeBody(BaseModel):
    mode: str


class KillPortBody(BaseModel):
    """结束端口监听者：`pid` 与 `port` 必须成对给。

    形状之外一概不在这里判：「这个 pid 到底是不是该端口的监听者」「是不是本控制台自己」
    都在用例层一次快照内完成（校验与终止贴在一起，避免 PID 复用的空子）。
    """

    pid: int
    port: int


class WatchdogBody(BaseModel):
    enabled: bool


class GroupBody(BaseModel):
    """分组批量动作：`group` 是界面上的分组名（中文），放在 body 里避免路径编码问题。"""

    group: str = ""


def build_service_routers(
    supervisor,
    watchdog,
    service_store,
    repo_root,
    reload_config,
    icon_for_cmd,
    pick_path,
    store,
    watchdog_running_getter=None,
) -> dict[str, APIRouter]:
    """构造 7 个官方槽前缀对应的 router 映射：`{prefix: APIRouter}`。

    参数 `store`（MemoryStore）与 `watchdog_running_getter` 由插件入口统一传入，
    当前路由不再直接读它们（事件查询归壳 `/api/events` 门面、健康检查归壳
    `/api/health` 通过 `apphub.service-control` 的 `health()` 提供），保留入参
    是为了与组合根约定对齐、避免调用方按位置传参时漂移。
    """
    # 明确消费入参，防止「接线接漏了却没人发现」；同时不改变路由语义。
    _ = (store, watchdog_running_getter)

    services_router = APIRouter()

    @services_router.get("/")
    def list_services() -> dict:
        return envelope(data=supervisor.catalog())

    @services_router.get("/{service_id}")
    def get_service(service_id: str) -> dict:
        return envelope(data=supervisor.service(service_id))

    @services_router.get("/{service_id}/log")
    def get_log(service_id: str, lines: int = 200) -> dict:
        return envelope(data=supervisor.tail(service_id, lines=max(10, min(lines, 5000))))

    @services_router.post("/{service_id}/start")
    def start(service_id: str, body: StartBody | None = None) -> dict:
        actual = body or StartBody()
        return envelope(data=supervisor.start(service_id, mode=actual.mode, force=actual.force))

    @services_router.post("/{service_id}/stop")
    def stop(service_id: str) -> dict:
        return envelope(data=supervisor.stop(service_id))

    @services_router.post("/{service_id}/restart")
    def restart(service_id: str, body: StartBody | None = None) -> dict:
        actual = body or StartBody()
        return envelope(data=supervisor.restart(service_id, mode=actual.mode, force=actual.force))

    @services_router.post("/{service_id}/mode")
    def set_mode(service_id: str, body: ModeBody) -> dict:
        return envelope(data=supervisor.set_mode(service_id, body.mode))

    @services_router.post("/{service_id}/focus")
    def focus(service_id: str) -> dict:
        """聚焦：有地址的开浏览器（服务类），没地址的把窗口切到前台（桌面类）。

        回包 `action` 是 `url` / `window` / `none`，界面据此给不同提示——
        「在浏览器打开了」和「窗口切到前台」不能都说成「已聚焦」。
        """
        return envelope(data=supervisor.focus_service(service_id))

    @services_router.get("/{service_id}/icon")
    def service_icon(service_id: str) -> Response:
        """条目当前方式那个程序的图标。

        没配图标的条目靠它自动出一张：`dotnet run` 是 .NET 图标、`python` 是 Python 图标。
        解析不出来回 404 而不是 500——「这个程序没有图标」不是服务端故障。
        """
        cmd, cwd = supervisor.icon_target(service_id)
        data = icon_for_cmd(cmd, cwd) if icon_for_cmd is not None else None
        if data is None:
            raise AppError(CODE_NOT_FOUND, f"解析不出 {service_id} 的程序图标", field="service_id")
        return Response(
            content=data,
            media_type="image/png",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    @services_router.post("/{service_id}/watchdog")
    def set_watchdog(service_id: str, body: WatchdogBody) -> dict:
        return envelope(data=supervisor.set_watchdog(service_id, body.enabled))

    ports_router = APIRouter()

    @ports_router.get("/")
    def list_ports() -> dict:
        return envelope(data={"ports": supervisor.ports()})

    @ports_router.post("/kill")
    def kill_port(body: KillPortBody) -> dict:
        """结束端口监听者（整棵进程树）。

        回包里的 `killed` 是**再探一次**的真实结果，不是「命令发出去了」：
        进程仍在或端口未释放时为 false，界面必须如实提示，不许当成功。
        """
        return envelope(data=supervisor.kill_port_owner(pid=body.pid, port=body.port))

    groups_router = APIRouter()

    @groups_router.post("/{action}")
    def group_action(action: str, body: GroupBody) -> dict:
        """`start` / `stop` / `restart` 整组；单条失败不影响其余（结果里逐条给）。"""
        return envelope(data=supervisor.group_action(body.group, action))

    tick_router = APIRouter()

    @tick_router.post("/")
    def tick() -> dict:
        """手动跑一轮：排障与单测用，生产由看门狗线程自动跑。"""
        result = watchdog.tick() if watchdog is not None else supervisor.tick()
        return envelope(data=result)

    config_router = APIRouter()

    @config_router.get("/")
    def get_config() -> dict:
        catalog = supervisor.catalog()
        return envelope(
            data={
                "repo_root": catalog["repo_root"],
                "tick_interval_s": catalog["tick_interval_s"],
                "warnings": catalog["warnings"],
            }
        )

    legends_router = APIRouter()

    @legends_router.get("/{service_id}/{filename}")
    def read_legend(service_id: str, filename: str) -> Response:
        """图片二进制，不走 envelope：前端要能直接当 `<img src>` 用。"""
        try:
            content, media_type = service_store.legend_file(service_id, filename)
        except FileNotFoundError as exc:
            raise AppError(CODE_NOT_FOUND, str(exc), field="legend") from exc
        except ValueError as exc:
            raise AppError(CODE_BAD_SERVICE, str(exc), field="legend") from exc
        return Response(content=content, media_type=media_type)

    admin_router = build_admin_router(
        service_store,
        supervisor,
        repo_root=repo_root,
        reload_config=reload_config,
        icon_for_cmd=icon_for_cmd,
        pick_path=pick_path,
    )

    return {
        "/api/services": services_router,
        "/api/ports": ports_router,
        "/api/groups": groups_router,
        "/api/tick": tick_router,
        "/api/config": config_router,
        "/api/admin/services": admin_router,
        "/api/legends": legends_router,
    }


__all__ = [
    "StartBody",
    "ModeBody",
    "KillPortBody",
    "WatchdogBody",
    "GroupBody",
    "build_service_routers",
]
