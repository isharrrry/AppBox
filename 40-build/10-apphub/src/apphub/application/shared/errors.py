"""业务错误：HTTP 仍回 200，靠 `code` 区分（与其他服务共用 envelope 口径）。

范围 6001~6099 为本工具私有，避免与外部服务的错误码冲突。
"""

CODE_NOT_FOUND = 6001
CODE_UNKNOWN_MODE = 6002
CODE_ALREADY_RUNNING = 6003
CODE_NOT_RUNNING = 6004
CODE_SPAWN_FAILED = 6005
CODE_PORT_IN_USE = 6006
CODE_BAD_CONFIG = 6007
CODE_WATCHDOG_OFF = 6008
CODE_STOP_FAILED = 6009
# 请求本身不合法（参数校验失败、不支持的动作）；与业务规则无关，但仍是 envelope 的一部分。
CODE_BAD_REQUEST = 6010
# 要结束的 PID 不是该端口当前的监听者：界面上的行是几秒前的扫描结果，进程可能已经退了、
# PID 被系统复用给别的进程。宁可不杀，也不能杀错。
CODE_PORT_OWNER_MISMATCH = 6011
# 目标是本控制台自己（或它的父进程链）：杀下去等于自杀，一律拒绝。
CODE_KILL_SELF = 6012
# 界面设了访问令牌，但请求没带或带错。这是「先过门再说别的」——被拒时其余接口一律不执行，
# 否则令牌就成了摆设：攻击者仍能起停进程、读日志、结束别人的端口。
CODE_UNAUTHORIZED = 6013
# 条目/分组的导入导出与增删改：形状对但语义不成立（id 重复、引用了不存在的方式等）。
CODE_BAD_SERVICE = 6014
# 以下为 apphub 新增能力（应用/仓库/传输/发布/部署）的业务码，仍落在 6001~6099 私有段。
CODE_APP_NOT_FOUND = 6015
CODE_APP_INVALID = 6016
# 仓库功能未解锁（未配置资源列表与令牌）或目标资源已被禁用。
CODE_REPO_LOCKED = 6017
# 传输任务当前状态不允许该动作（如已取消的任务不能暂停）。
CODE_TRANSFER_STATE = 6018
CODE_REPO_AUTH = 6019
CODE_PUBLISH_FAILED = 6020
CODE_DEPLOY_MANIFEST = 6021
CODE_DEPLOY_CONFLICT = 6022
CODE_CONFIG_INVALID = 6023
CODE_RESOURCE_OFF = 6024
# ---------------------------------------------------------------- 插件宿主（6025~6035）
# 插件未安装/未启用/未激活/安全模式跳过；或 /api/events 当前没有事件日志提供方。
CODE_PLUGIN_NOT_ENABLED = 6025
CODE_PLUGIN_NOT_FOUND = 6026
# manifest.json 解析失败、字段非法、目录名不符、entries 越界/缺失、contributes 含未知键。
CODE_PLUGIN_MANIFEST = 6027
# apiVersion 或 requires.apiVersion 主版本与宿主不兼容（运行态 incompatible）。
CODE_PLUGIN_API_VERSION = 6028
# 当前状态不允许操作；或超时锁定期间再次激活；或 ctx 失效后的迟到写入。
CODE_PLUGIN_STATE = 6029
# 路由/前缀/槽位/capability FQN/设置 Tab id 冲突、核心槽违规、依赖环、包名冲突。
CODE_PLUGIN_CONFLICT = 6030
CODE_PLUGIN_CONSENT_REQUIRED = 6031
CODE_PLUGIN_ACTIVATE = 6032
# 应用包内 apphub.yaml 的 plugins 声明非法（路径越界/找不到 manifest 等）。
CODE_PLUGIN_PACKAGE = 6033
CODE_PLUGIN_IN_USE = 6034
CODE_PLUGIN_CONFIG_CONFLICT = 6035
CODE_INTERNAL = 6999


class AppError(Exception):
    """带业务码的异常；由 HTTP 适配器统一转 envelope。"""

    def __init__(self, code: int, message: str, *, field: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
