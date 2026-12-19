"""条目与运行态的数据结构：不可变清单 + 可变运行态。

一条「服务条目」对应界面上的一行（例如一个 Web 服务），里面按启动方式分若干个
`ModeSpec`（例如 server / desktop），并落在 `ServiceSpec.modes` 与 `default_mode` 上。
"""

import socket
from dataclasses import asdict, dataclass, field

# 运行态取值：判据只在这里定义一次，前端与看门狗都读它。
STATUS_STOPPED = "stopped"
STATUS_STARTING = "starting"
STATUS_RUNNING = "running"
STATUS_STOPPING = "stopping"
STATUS_FAILED = "failed"

STATUS_NAMES = (
    STATUS_STOPPED,
    STATUS_STARTING,
    STATUS_RUNNING,
    STATUS_STOPPING,
    STATUS_FAILED,
)

# 就绪三态。中间那一态是必须的：端口在听但监听者不在我方进程树里时，
# 「没起来」和「起来了但进程树快照看不全」长得一模一样，而两种处置方向相反
# （前者该继续等，后者杀进程会误杀活服务）。
READY_YES = "yes"
READY_UNVERIFIED = "unverified"
READY_NO = "no"


@dataclass(frozen=True)
class ListeningPort:
    """一条监听中的端口记录；平台适配器产出，用例层只读。"""

    port: int
    pid: int
    process_name: str
    command: str
    address: str


@dataclass(frozen=True)
class ModeSpec:
    """一种启动方式：命令、工作目录、监听端口、健康检查地址。"""

    key: str
    label: str
    cwd: str
    cmd: str
    # 该方式「应当」监听的端口；desktop 这类无端口方式留空。
    ports: tuple[int, ...] = ()
    # 浏览器访问地址；空表示不起页面。
    url: str = ""
    env: dict[str, str] = field(default_factory=dict)
    # 命令原本占用的端口是否固定：False 表示端口由程序自己决定（如 uvicorn 读环境变量）。
    ports_fixed: bool = True
    # 结构化启动（新应用、包内服务）：直接传可执行文件与参数数组，不经过 shell。
    # `executable` 为空表示沿用上面的 `cmd`（手工服务的老路径，行为不变）。
    executable: str = ""
    args: tuple[str, ...] = ()
    # 只有 cmd 路径看这个开关；结构化启动不继承控制台环境（避免泄露令牌）。
    inherit_env: bool = True


@dataclass(frozen=True)
class LegendItem:
    """一条图例：运维看的「这个服务常见长什么样」的截图 + 一句话说明。"""

    title: str
    # 相对 config/legends/ 的路径，如 "demo-web/overview.png"。
    image: str


@dataclass(frozen=True)
class ServiceSpec:
    """界面上的一个条目。"""

    id: str
    label: str
    group: str
    note: str
    modes: dict[str, ModeSpec]
    default_mode: str
    # 看门狗默认开关与轮询周期（秒）。
    watchdog: bool = False
    interval_s: float = 5.0
    # 拉起后多久还算「启动中」；超时判 failed，避免看门狗对慢启动反复补拉。
    startup_timeout_s: float = 90.0
    # 图标名（前端 Icon 组件的 key），空 = 用默认图标。
    icon: str = ""
    # 图例列表，空 = 没有图例。
    legend: tuple[LegendItem, ...] = ()
    # 来自应用部署配置（apphub.yaml）的托管条目：记录所属应用 id；手工/基线条目为空。
    # 它不是起停行为的一部分，热重载差异判断不会因为展示归属变化要求重启进程。
    managed_by_app: str = ""
    # 托管条目的安装与包内服务标识：界面「解绑」据此定位，不必从 id 反推。
    managed_install_id: str = ""
    managed_bundle_service_id: str = ""


@dataclass
class RunState:
    """单个条目的运行态；看门狗与 HTTP 共用同一份。

    **两种时间基准不能混用**，这是被真实缺陷打出来的：

    - `started_at` / `stopped_at` / `last_watch_at` 是 **unix 秒（wall clock）**。
      前端拿它们算「多久以前」，契约里就是 unix 秒；写成 `time.monotonic()`
      会被当成 1970 年附近的时刻，界面显示「两万天前」。
    - `started_mono` / `last_watch_mono` 是 **单调时钟**，只给「启动超时」「退避间隔」
      这类做差判断用。单调时钟的零点随进程重启而变，所以它**绝不能**跨重启复用、
      也不出现在任何出参里。
    """

    service_id: str
    mode: str = ""
    status: str = STATUS_STOPPED
    pid: int | None = None
    started_at: float | None = None
    stopped_at: float | None = None
    exit_code: int | None = None
    last_error: str = ""
    # 本工具拉起的次数（含看门狗补拉与重启后接续），用于界面显示与防抖判断。
    starts: int = 0
    # 连续失败次数：看门狗按它做指数退避，避免对必崩的条目高频补拉。
    failures: int = 0
    # 看门狗开关（条目级，与 ServiceSpec.watchdog 的默认值分离，允许运行时改）。
    watchdog: bool = False
    # 手动停止后置 True：阻止看门狗把它拉回来。手动启动或重新打开值守时清除。
    # 这是「点了停止又被拉起」的唯一防线，看门狗每轮都要先看它。
    watch_suppressed: bool = False
    # 看门狗最近一次动作时间与原因，供「值守事件」列与日志。
    last_watch_at: float | None = None
    last_watch_reason: str = ""
    # 单调时钟的两个基准：只做差，不出参。
    started_mono: float | None = None
    last_watch_mono: float | None = None
    # 这个进程不是本次运行拉起的，而是重启后从磁盘记录接续回来的。
    # 它的意义只有一个：超时未就绪时**不许杀**——那不是本工具拉起的东西，
    # 杀掉可能是别人的常驻服务（见 `Supervisor._collect`）。
    adopted: bool = False

    def snapshot(self) -> dict:
        """出参：字段名一旦发布就是前端契约，新增只能追加。"""
        return {
            "service_id": self.service_id,
            "mode": self.mode,
            "status": self.status,
            "pid": self.pid,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "exit_code": self.exit_code,
            "last_error": self.last_error,
            "starts": self.starts,
            "failures": self.failures,
            "watchdog": self.watchdog,
            "watch_suppressed": self.watch_suppressed,
            "last_watch_at": self.last_watch_at,
            "last_watch_reason": self.last_watch_reason,
        }


# ---------------------------------------------------------------- 资源上报共享模型
# 从 application/telemetry/resource.py 下沉到共享层（P1）：
# - 服务插件（application/services/config.py 的 ConsoleConfig）与资源插件都要用；
# - 插件不能跨插件 import 对方实现，因此唯一存放处是 shared.models，经 plugin_sdk re-export。

DEFAULT_RESOURCE_URL = "http://127.0.0.1:8008/api/resources/heartbeat"
DEFAULT_RESOURCE_ROLE = "部署中枢"
DEFAULT_RESOURCE_INTERVAL_S = 10.0

MAX_RESOURCE_NODE_ID = 64
MAX_RESOURCE_ROLE = 32
MAX_RESOURCE_EXTENSIONS = 32
MIN_RESOURCE_INTERVAL_S = 1.0
MAX_RESOURCE_INTERVAL_S = 300.0


@dataclass
class ResourceReportConfig:
    """资源上报开关与身份；改这里就等于改界面上那张表单。"""

    enabled: bool = False
    url: str = DEFAULT_RESOURCE_URL
    token: str = ""
    # 空串 = 用主机名；显式给了就用它（资源接收端按 node_id 覆盖最新值）。
    node_id: str = ""
    role: str = DEFAULT_RESOURCE_ROLE
    interval_s: float = DEFAULT_RESOURCE_INTERVAL_S
    # 是否上报扩展监视：条目摘要一条 + 本机 IP / 网卡 / 网速。
    include_services: bool = True

    def resolved_node_id(self) -> str:
        return (self.node_id or socket.gethostname())[:MAX_RESOURCE_NODE_ID]

    def validate(self) -> None:
        """与资源接收端的校验口径对齐，避免发出去才被拒。"""
        if not self.url.startswith(("http://", "https://")):
            raise ValueError("上报地址必须以 http:// 或 https:// 开头")
        if not self.role.strip():
            raise ValueError("本机角色不能为空")
        if len(self.role) > MAX_RESOURCE_ROLE:
            raise ValueError(f"本机角色最多 {MAX_RESOURCE_ROLE} 字符")
        if len(self.resolved_node_id()) > MAX_RESOURCE_NODE_ID:
            raise ValueError(f"本机名称最多 {MAX_RESOURCE_NODE_ID} 字符")
        if not (MIN_RESOURCE_INTERVAL_S <= self.interval_s <= MAX_RESOURCE_INTERVAL_S):
            raise ValueError(
                f"上报周期必须在 {MIN_RESOURCE_INTERVAL_S:.0f}~{MAX_RESOURCE_INTERVAL_S:.0f} 秒之间"
            )

    def to_dict(self) -> dict:
        """出参：`token` 不返回明文，只回报有没有配。"""
        data = asdict(self)
        data.pop("token", None)
        data["token_set"] = bool(self.token)
        data["node_id"] = self.resolved_node_id()
        return data
