"""调试 MCP 的协议门面与本地监听（只做协议/传输，不含业务规则）。

协议口径：JSON-RPC 2.0 over HTTP POST：
- `initialize` → 协议版本与 serverInfo；
- `tools/list` → 工具清单，带 `write` / `dangerous` 标记与 MCP annotations；
- `tools/call` → 调用工具，统一返回 `{ok, data}` 或 `{ok:false, code, message}`。

工具业务失败（AppError、缺依赖、未知工具）也包装成 `{ok:false, code, message}`
放进结构化结果里（isError=true），避免调用方还要区分 JSON-RPC 错误与业务错误。
只接受本机回环来源（client / Host / Origin 校验），默认不启动，由 runtime 按环境变量决定。
"""

from __future__ import annotations

import json
import os
import socket
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from apphub.application.shared.errors import CODE_BAD_REQUEST, CODE_INTERNAL, AppError

PROTOCOL_VERSION = "2025-06-18"

JSON_PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

MAX_BODY_BYTES = 1024 * 1024


class McpProtocolError(Exception):
    def __init__(self, rpc_code: int, message: str) -> None:
        super().__init__(message)
        self.rpc_code = rpc_code
        self.message = message


@dataclass
class McpTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]
    write: bool = False
    dangerous: bool = False
    domain: str = ""


def schema(
    properties: dict[str, Any] | None = None, required: list[str] | None = None
) -> dict[str, Any]:
    obj: dict[str, Any] = {"type": "object", "properties": properties or {}}
    if required:
        obj["required"] = list(required)
    return obj


def prop(kind: str, description: str = "") -> dict[str, Any]:
    return {"type": kind, "description": description}


def _json_text(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


class McpServer:
    def __init__(
        self,
        server_name: str,
        server_version: str,
        tools: list[McpTool],
        tools_provider: Callable[[], list[McpTool]] | None = None,
    ) -> None:
        self._server_name = server_name
        self._server_version = server_version
        # 旧行为：静态清单保存在 _fixed_tools；新桥接：tools_provider 每次动态取最新清单，
        # 这样插件启停后 tools/list 与 tools/call 立即反映属主 active 状态，无需重建 server。
        self._fixed_tools = list(tools)
        self._tools_provider = tools_provider

    @property
    def tools(self) -> list[McpTool]:
        """当前工具清单：有 tools_provider 时每次重新求值（返回浅拷贝防止调用方改内部状态）。"""
        if self._tools_provider is not None:
            return list(self._tools_provider() or [])
        return list(self._fixed_tools)

    @tools.setter
    def tools(self, value: list[McpTool]) -> None:
        # 兼容旧调用方直接赋值 server.tools 的写法（等价于替换静态清单）。
        self._fixed_tools = list(value)

    def list_tools(self) -> list[McpTool]:
        return self.tools

    # ------------------------------------------------------------ 入口

    def handle_request(
        self, raw: bytes, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, Any] | None]:
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 200, self._error_body(None, JSON_PARSE_ERROR, "请求体不是合法 JSON")
        if not isinstance(body, dict):
            return 200, self._error_body(None, INVALID_REQUEST, "JSON-RPC 请求必须是对象")

        rid = body.get("id")
        method = str(body.get("method") or "")
        if "id" not in body or method.startswith("notifications/"):
            # JSON-RPC 通知：Streamable HTTP 约定回 202 无正文
            return 202, None

        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        try:
            if method == "initialize":
                result = self._initialize(params)
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self._tool_descriptors()}
            elif method == "tools/call":
                result = self._call_tool(params)
            else:
                raise McpProtocolError(METHOD_NOT_FOUND, f"未知方法：{method}")
        except McpProtocolError as exc:
            return 200, self._error_body(rid, exc.rpc_code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 协议门面兜底
            return 200, self._error_body(rid, INTERNAL_ERROR, str(exc))
        return 200, {"jsonrpc": "2.0", "id": rid, "result": result}

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = str(params.get("protocolVersion") or "").strip()
        return {
            "protocolVersion": requested or PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self._server_name, "version": self._server_version},
        }

    def _tool_descriptors(self) -> list[dict[str, Any]]:
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
                "write": bool(tool.write),
                "dangerous": bool(tool.dangerous),
                "annotations": {
                    "readOnlyHint": not tool.write,
                    "destructiveHint": bool(tool.dangerous),
                },
            }
            for tool in self.list_tools()
        ]

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "").strip()
        if not name:
            raise McpProtocolError(INVALID_PARAMS, "缺少工具名 name")
        args = params.get("arguments")
        if not isinstance(args, dict):
            args = {}
        # 关键：调用瞬间重新取最新清单，插件被停用后同名工具不再被旧缓存命中。
        tool = next((item for item in self.list_tools() if item.name == name), None)
        if tool is None:
            return self._tool_result(
                {
                    "ok": False,
                    "code": CODE_BAD_REQUEST,
                    "message": f"未注册的工具：{name}",
                }
            )
        try:
            data = tool.handler(args)
        except AppError as exc:
            payload: dict[str, Any] = {
                "ok": False,
                "code": exc.code,
                "message": exc.message,
            }
            if exc.field:
                payload["field"] = exc.field
            return self._tool_result(payload)
        except Exception as exc:  # noqa: BLE001 - 工具失败属于结果的一部分
            return self._tool_result(
                {"ok": False, "code": CODE_INTERNAL, "message": str(exc)}
            )
        if isinstance(data, dict) and "ok" in data:
            payload = data
        else:
            payload = {"ok": True, "data": data}
        return self._tool_result(payload)

    @staticmethod
    def _tool_result(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": _json_text(payload)}],
            "structuredContent": payload,
            "isError": not bool(payload.get("ok", True)),
        }

    @staticmethod
    def _error_body(rid: Any, rpc_code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": rpc_code, "message": message},
        }


# ---------------------------------------------------------------- 本地 HTTP 监听


def _allowed_host(host_header: str) -> bool:
    name = (host_header or "").strip().lower()
    if name.startswith("["):
        name = name[1:].split("]", 1)[0]
    else:
        name = name.split(":", 1)[0]
    return name in {"127.0.0.1", "localhost", "::1"}


def _allowed_origin(origin_header: str) -> bool:
    origin = (origin_header or "").strip()
    if not origin:
        return True
    lowered = origin.lower()
    if lowered.startswith("http://"):
        host = lowered[len("http://") :].split("/", 1)[0]
    elif lowered.startswith("https://"):
        host = lowered[len("https://") :].split("/", 1)[0]
    else:
        return False
    return _allowed_host(host)


class _McpHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(
                    socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1  # type: ignore[attr-defined]
                )
            except OSError:
                pass
        super().server_bind()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "apphub-mcp/1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _send_json(self, status: int, payload: dict[str, Any] | None) -> None:
        if payload is None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _reject(self, status: int) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path not in ("/mcp", "/"):
            self._reject(404)
            return
        remote = self.client_address[0] if self.client_address else ""
        if (
            remote not in {"127.0.0.1", "::1"}
            or not _allowed_host(self.headers.get("Host", ""))
            or not _allowed_origin(self.headers.get("Origin", ""))
        ):
            self._reject(403)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length < 0 or length > MAX_BODY_BYTES:
            self._reject(413)
            return
        raw = self.rfile.read(length) if length else b""
        server: McpServer = self.server.mcp_server  # type: ignore[attr-defined]
        status, payload = server.handle_request(raw, dict(self.headers.items()))
        self._send_json(status, payload)

    def do_GET(self) -> None:  # noqa: N802
        self._reject(405)

    def do_PUT(self) -> None:  # noqa: N802
        self._reject(405)

    def do_DELETE(self) -> None:  # noqa: N802
        self._reject(405)


class McpListener:
    """本机监听句柄：调用方保留引用，`stop()` 关闭服务与线程。"""

    def __init__(self, httpd: _McpHttpServer, thread: threading.Thread) -> None:
        self._httpd = httpd
        self._thread = thread
        self._stopped = False
        self.host = str(httpd.server_address[0])
        self.port = int(httpd.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}/mcp"

    @property
    def running(self) -> bool:
        return not self._stopped

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            if self._thread.is_alive():
                self._thread.join(timeout=2.0)


def start_listener(
    server: McpServer, *, host: str = "127.0.0.1", port: int = 0
) -> McpListener:
    """绑定本机回环地址并起后台线程；端口占用时抛 OSError。"""
    httpd = _McpHttpServer((host, int(port)), _Handler)
    httpd.mcp_server = server  # type: ignore[attr-defined]
    thread = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.1},
        name=f"apphub-mcp-{httpd.server_address[1]}",
        daemon=True,
    )
    thread.start()
    return McpListener(httpd, thread)
