"""进程名标签：给「端口来源按端口号认不出来」的行补一个人能读的名字。

端口标签解决的是「3389 是远程桌面」——它按端口号认。但同一个程序常常监听一个
谁都想不到的端口（`SunloginClient.exe` 在 1035/16308、`clash-win64.exe` 在 1061/7890），
只按端口号永远认不全。这里按**进程名**再补一层。

为什么两层而不是一层：
- 端口标签能说出「这个端口通常是干什么的」，与进程无关，是通用知识；
- 进程名标签能说出「这个程序是谁」，但它认不出端口冲突、双绑定这类情况；
两者互补，缺一层就会有一大批行停在「清单外」。

匹配是**进程名精确匹配、不区分大小写**（`SunloginClient.exe` 与 `sunloginclient.exe`
等价）。不做通配：`*clash*` 这种写法看起来方便，实际会把 `clash` 与 `clashx` 混为一谈，
而这里每一行都对应机器上真实在跑的东西，猜错比留空更糟。

优先级（在用例层实现）：受管条目 > 端口标签 > 进程名标签 > 空。
"""

from dataclasses import dataclass

# 显示名长度上限：再长会把「来源」列撑成两行。
MAX_NAME_LEN = 40
# 条目数上限：它是人手维护的对照表，不是防火墙规则集。
MAX_LABELS = 300
MAX_MATCH_LEN = 120


@dataclass(frozen=True)
class ProcessLabel:
    """一条标签：`match` 是进程名（文件名），`name` 是显示名。"""

    match: str
    name: str

    def covers(self, process_name: str) -> bool:
        """这个进程名是不是本条；大小写不敏感，前后空白无关。"""
        left = str(self.match or "").strip().lower()
        right = str(process_name or "").strip().lower()
        return bool(left) and left == right

    def to_dict(self) -> dict:
        return {"match": self.match, "name": self.name}


def normalize(rows) -> tuple[ProcessLabel, ...]:
    """界面/文件来的结构 → 校验过的元组；任何一条不合法都抛 `ValueError`（不半更新）。

    接受三种形状：`[{"match": "node.exe", "name": "Node.js"}]`、`[["node.exe", "Node.js"]]`，
    以及字符串 `["node.exe"]`（这时显示名就等于进程名，省得同一句话写两遍）。
    """
    if rows is None:
        return ()
    if not isinstance(rows, (list, tuple)):
        raise ValueError("进程名标签必须是一个列表")
    if len(rows) > MAX_LABELS:
        raise ValueError(f"进程名标签最多 {MAX_LABELS} 条（当前 {len(rows)} 条）")

    labels: list[ProcessLabel] = []
    for index, row in enumerate(rows, start=1):
        if isinstance(row, dict):
            match = str(row.get("match") or "").strip()
            name = str(row.get("name") or "").strip()
        elif isinstance(row, (list, tuple)):
            if len(row) != 2:
                raise ValueError(f"第 {index} 条：要写成 [进程名, 显示名] 两项")
            match = str(row[0] or "").strip()
            name = str(row[1] or "").strip()
        elif isinstance(row, str):
            match = row.strip()
            name = match
        else:
            raise ValueError(f"第 {index} 条：写法不认识（要对象、两项数组或字符串）")

        if not match:
            raise ValueError(f"第 {index} 条：进程名不能为空")
        if len(match) > MAX_MATCH_LEN:
            raise ValueError(f"第 {index} 条：进程名太长（上限 {MAX_MATCH_LEN} 字符）")
        if not name:
            raise ValueError(f"第 {index} 条：显示名不能为空")
        if len(name) > MAX_NAME_LEN:
            raise ValueError(f"第 {index} 条：显示名太长（上限 {MAX_NAME_LEN} 字符）")
        labels.append(ProcessLabel(match=match, name=name))
    return tuple(labels)


def lookup(labels, process_name: str) -> str:
    """按进程名找显示名；先写先赢，没命中给空串。"""
    for label in labels or ():
        if label.covers(process_name):
            return label.name
    return ""


# 内置默认表。覆盖三类：Windows 自身进程、本机常见的开发/数据库/远程/代理工具、
# 以及「名字看不出是什么」但实际很常见的那几个（`jhi_service.exe`、`memurai.exe`）。
# 每条都只写**能确认用途**的；拿不准的宁可不写，让那一行停在「清单外」。
DEFAULT_PROCESS_LABELS: tuple[ProcessLabel, ...] = tuple(
    ProcessLabel(match=match, name=name)
    for match, name in (
        # ---- Windows 自身 ----
        ("system", "Windows 系统进程"),
        ("smss.exe", "Windows 会话管理"),
        ("csrss.exe", "Windows 客户端/服务运行时"),
        ("wininit.exe", "Windows 初始化"),
        ("winlogon.exe", "Windows 登录"),
        ("services.exe", "Windows 服务控制管理器"),
        ("lsass.exe", "Windows 安全认证"),
        ("svchost.exe", "Windows 服务宿主"),
        ("spoolsv.exe", "Windows 打印后台"),
        ("explorer.exe", "Windows 资源管理器"),
        ("dwm.exe", "桌面窗口管理器"),
        ("taskhostw.exe", "Windows 任务宿主"),
        ("runtimebroker.exe", "Windows 运行时中转"),
        ("searchindexer.exe", "Windows 搜索索引"),
        ("sihost.exe", "Windows 外壳基础结构"),
        ("fontdrvhost.exe", "Windows 字体驱动宿主"),
        ("audiodg.exe", "Windows 音频设备"),
        # ---- 安全软件 ----
        ("msmpeng.exe", "Windows Defender"),
        ("360tray.exe", "360 安全卫士"),
        ("360sd.exe", "360 杀毒"),
        ("qqpctray.exe", "腾讯电脑管家"),
        ("hipstray.exe", "火绒安全"),
        ("hipsdaemon.exe", "火绒安全服务"),
        # ---- 远程控制 ----
        ("sunloginclient.exe", "向日葵远程控制"),
        ("sunloginremote.exe", "向日葵远程控制"),
        ("todesk.exe", "ToDesk 远程控制"),
        ("anydesk.exe", "AnyDesk 远程控制"),
        ("rustdesk.exe", "RustDesk 远程控制"),
        ("teamviewer.exe", "TeamViewer 远程控制"),
        ("mstsc.exe", "Windows 远程桌面客户端"),
        # ---- 代理与组网 ----
        ("clash-win64.exe", "Clash 代理内核"),
        ("clash.exe", "Clash 代理内核"),
        ("clash for windows.exe", "Clash for Windows"),
        ("mihomo.exe", "Clash Meta 内核"),
        ("v2ray.exe", "V2Ray 代理"),
        ("xray.exe", "Xray 代理"),
        ("sing-box.exe", "sing-box 代理"),
        ("zerotier-one_x64.exe", "ZeroTier 虚拟组网"),
        ("zerotier-one.exe", "ZeroTier 虚拟组网"),
        ("tailscale.exe", "Tailscale 虚拟组网"),
        ("tailscaled.exe", "Tailscale 虚拟组网"),
        ("frpc.exe", "frp 内网穿透（客户端）"),
        ("frps.exe", "frp 内网穿透（服务端）"),
        ("wireguard.exe", "WireGuard VPN"),
        # ---- 开发与运行时 ----
        ("node.exe", "Node.js 运行时"),
        ("python.exe", "Python 运行时"),
        ("pythonw.exe", "Python 运行时"),
        ("java.exe", "Java 运行时"),
        ("javaw.exe", "Java 运行时"),
        ("dotnet.exe", ".NET 运行时"),
        ("go.exe", "Go 工具链"),
        ("cargo.exe", "Rust 工具链"),
        ("git.exe", "Git"),
        ("code.exe", "Visual Studio Code"),
        ("msedge.exe", "Edge 浏览器"),
        ("chrome.exe", "Chrome 浏览器"),
        ("firefox.exe", "Firefox 浏览器"),
        # ---- 服务器与数据库 ----
        ("nginx.exe", "Nginx"),
        ("httpd.exe", "Apache HTTP"),
        ("php-cgi.exe", "PHP"),
        ("postgres.exe", "PostgreSQL"),
        ("mysqld.exe", "MySQL"),
        ("memurai.exe", "Memurai（Redis 兼容）"),
        ("redis-server.exe", "Redis"),
        ("mongod.exe", "MongoDB"),
        ("sqlservr.exe", "SQL Server"),
        ("elasticsearch.exe", "Elasticsearch"),
        ("rabbitmq-server.exe", "RabbitMQ"),
        # ---- 容器与虚拟化 ----
        ("docker.exe", "Docker CLI"),
        ("dockerd.exe", "Docker 引擎"),
        ("com.docker.backend.exe", "Docker Desktop"),
        ("vmmem.exe", "虚拟机内存进程"),
        # ---- 说不清名字的常见件 ----
        ("jhi_service.exe", "Intel 管理引擎（AMT）"),
        ("lms.exe", "Intel 本地管理服务"),
        ("sshd.exe", "OpenSSH 服务端"),
    )
)


__all__ = [
    "DEFAULT_PROCESS_LABELS",
    "MAX_LABELS",
    "MAX_MATCH_LEN",
    "MAX_NAME_LEN",
    "ProcessLabel",
    "lookup",
    "normalize",
]
