"""插件化壳的入站 HTTP 层：组合入口与统一 envelope。"""

from apphub.adapters.inbound.shell_http.app import create_shell_app, mount_shell_routes
from apphub.adapters.inbound.shell_http.envelope import CODE_OK, envelope

__all__ = ["CODE_OK", "create_shell_app", "envelope", "mount_shell_routes"]
