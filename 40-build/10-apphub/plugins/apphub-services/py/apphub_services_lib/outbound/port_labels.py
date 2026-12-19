"""端口来源标签：给「清单外的端口」一个人能读的名字。

端口页只按受管清单认来源时，一屏里绝大多数行都是「清单外」——看不出 3389 是远程桌面、
6379 是缓存、49664 只是 Windows 的动态端口段。这里内置一份系统常见端口的名字，用户可在
设置里整份改写（改了就整份覆盖，不是逐条合并：逐条合并会让「删掉一条」变成不可能）。

匹配写成端口或闭区间（`8000-8100`），按列表顺序**先写先赢**——所以范围宽的兜底项
（如 `49152-65535` 动态端口段）必须排在特例后面。
"""

from dataclasses import dataclass

# 名称长度上限：再长会把端口表的「来源」列撑成两行，反而更难读。
MAX_NAME_LEN = 40
# 条目数上限：它是人手维护的对照表，不是防火墙规则集。
MAX_LABELS = 200
MIN_PORT = 1
MAX_PORT = 65535


@dataclass(frozen=True)
class PortLabel:
    """一条标签：`match` 是端口或闭区间，`name` 是显示名。"""

    match: str
    name: str

    def covers(self, port: int) -> bool:
        """这个端口落不落在本条的范围内；`match` 写坏了返回 False（不抛）。"""
        span = parse_match(self.match)
        if span is None:
            return False
        return span[0] <= port <= span[1]

    def to_dict(self) -> dict:
        return {"match": self.match, "name": self.name}


def parse_match(match: str) -> tuple[int, int] | None:
    """`'3389'` → `(3389, 3389)`；`'8000-8100'` → `(8000, 8100)`；写坏返回 None。"""
    text = str(match or "").strip()
    if not text:
        return None
    low_text, sep, high_text = text.partition("-")
    try:
        low = int(low_text.strip())
        high = int(high_text.strip()) if sep else low
    except ValueError:
        return None
    if not (MIN_PORT <= low <= MAX_PORT and MIN_PORT <= high <= MAX_PORT) or low > high:
        return None
    return low, high


def normalize(rows) -> tuple[PortLabel, ...]:
    """界面/文件来的结构 → 校验过的元组；任何一条不合法都抛 `ValueError`（不半更新）。

    接受两种形状：`[{"match": "3389", "name": "远程桌面"}]` 与 `[["3389", "远程桌面"]]`，
    后者是手写 json 时最省事的写法。
    """
    if rows is None:
        return ()
    if not isinstance(rows, (list, tuple)):
        raise ValueError("端口来源标签必须是一个列表")
    if len(rows) > MAX_LABELS:
        raise ValueError(f"端口来源标签最多 {MAX_LABELS} 条（当前 {len(rows)} 条）")

    labels: list[PortLabel] = []
    for index, row in enumerate(rows, start=1):
        if isinstance(row, dict):
            match = str(row.get("match", "")).strip()
            name = str(row.get("name", "")).strip()
        elif isinstance(row, (list, tuple)) and len(row) >= 2:
            match = str(row[0]).strip()
            name = str(row[1]).strip()
        else:
            raise ValueError(f"第 {index} 条端口来源标签格式不对（要 {{match, name}}）")

        span = parse_match(match)
        if span is None:
            raise ValueError(
                f"第 {index} 条的端口写法不对：{match!r}（要 1~{MAX_PORT} 的端口，或 8000-8100 这样的闭区间）"
            )
        if not name:
            raise ValueError(f"第 {index} 条（{match}）没有填名称")
        if len(name) > MAX_NAME_LEN:
            raise ValueError(f"第 {index} 条的名称太长（{len(name)} 字，上限 {MAX_NAME_LEN}）")
        labels.append(PortLabel(match=match, name=name))
    return tuple(labels)


def lookup(labels: tuple[PortLabel, ...], port: int) -> str:
    """按先写先赢取名字；没有命中的返回空串。"""
    for label in labels:
        if label.covers(port):
            return label.name
    return ""


# 内置默认：系统与常见中间件的固定端口。
#
# 只放「固定端口」的服务：像 uvicorn / vite 这类可以由命令行随意指定端口的开发服务，
# 写了会在别人的机器上误报。动态端口段放最后，它必须兜在所有特例之后。
DEFAULT_PORT_LABELS: tuple[PortLabel, ...] = (
    PortLabel("22", "SSH 远程登录"),
    PortLabel("80", "HTTP 网站服务"),
    PortLabel("135", "Windows RPC"),
    PortLabel("139", "Windows 网络共享"),
    PortLabel("443", "HTTPS 网站服务"),
    PortLabel("445", "Windows 文件共享"),
    PortLabel("1433", "SQL Server 数据库"),
    PortLabel("1521", "Oracle 数据库"),
    PortLabel("3000", "Node.js 开发服务"),
    PortLabel("3306", "MySQL 数据库"),
    PortLabel("3389", "Windows 远程桌面"),
    PortLabel("4200", "Angular 开发服务"),
    PortLabel("5040", "Windows 系统服务"),
    PortLabel("5173", "Vite 开发服务"),
    PortLabel("5432", "PostgreSQL 数据库"),
    PortLabel("6379", "Redis 缓存"),
    PortLabel("7680", "Windows 交付优化"),
    PortLabel("8000", "Python 开发服务"),
    PortLabel("8080", "备用 Web 服务"),
    PortLabel("8443", "备用 HTTPS 服务"),
    PortLabel("8888", "Jupyter 笔记本"),
    PortLabel("9090", "Prometheus 监控"),
    PortLabel("27017", "MongoDB 数据库"),
    PortLabel("49152-65535", "Windows 动态端口段"),
)


__all__ = [
    "DEFAULT_PORT_LABELS",
    "MAX_LABELS",
    "MAX_NAME_LEN",
    "PortLabel",
    "lookup",
    "normalize",
    "parse_match",
]
