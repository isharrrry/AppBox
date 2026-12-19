"""资源服务（独立端口）的 HTTP 服务实现。

只负责 HTTP 传输：解析路径/查询参数/Range 头、Bearer 令牌头、上传 body 与
`X-App-Meta`，业务规则（鉴权有效期、scopes、同版本冲突、可见性）全部交给
`application/publishing/usecase.py` 的 PublishingService。
实现放在 application 层以通过 `host/tests/test_architecture.py` 的依赖方向门禁，
对外由 `adapters/inbound/repository_http/server.py` 按原路径转出 `RepositoryHttpServer`。

注意点：
- 服务端监听用标准库 `ThreadingHTTPServer` 起后台线程，不阻塞控制台；
- Windows 上默认的 `SO_REUSEADDR` 可能允许两个进程绑同一端口，端口冲突就检测不出来。
  这里在 Windows 改用 `SO_EXCLUSIVEADDRUSE`，保证「端口被占用」会如实抛 OSError；
- 包下载按 64KB 分块写响应，期间通过 `acquire_reader/release_reader` 让下架操作
  等到读者结束再清理快照文件。
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from apphub_apps_lib.publishing.model import ResourceError

STREAM_CHUNK = 64 * 1024
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class _ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """可检测端口冲突的 HTTP 服务器。

    POSIX 下保留 `SO_REUSEADDR`（便于 TIME_WAIT 后快速重启），Windows 下改为
    独占绑定：否则两次绑定同一端口都可能成功，配置页就无法提示「端口冲突」。
    """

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


def _parse_range(header: str, total: int) -> tuple[int, int] | None:
    """解析单段 `Range: bytes=start-end`；不合法返回 None（回 416）。"""
    match = _RANGE_RE.match((header or "").strip())
    if match is None:
        return None
    start_text, end_text = match.group(1), match.group(2)
    if not start_text and not end_text:
        return None
    if not start_text:
        # 后缀范围：最后 N 字节
        suffix = int(end_text)
        if suffix <= 0 or total <= 0:
            return None
        start = max(0, total - suffix)
        return start, total - 1
    start = int(start_text)
    if start >= total or start < 0:
        return None
    if end_text:
        end = int(end_text)
        if end < start:
            return None
        end = min(end, total - 1)
    else:
        end = total - 1
    return start, end


class _RepositoryHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "apphub-resource/1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - 保持控制台日志干净
        return

    # ------------------------------------------------------------ 响应工具

    def _send_json(
        self, status: int, payload: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_error(self, error: ResourceError) -> None:
        self._send_json(
            error.status,
            {"ok": False, "code": error.code, "message": error.message},
        )

    def _bearer_token(self) -> str:
        raw = self.headers.get("Authorization") or ""
        if raw[:7].lower() != "bearer ":
            return ""
        return raw[len("Bearer ") :].strip()

    @property
    def publishing(self):
        return self.server.publishing  # type: ignore[attr-defined]

    # ------------------------------------------------------------ GET / HEAD

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._handle_read(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_read(head_only=True)

    def _handle_read(self, *, head_only: bool) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path == "/v1/health":
                self._send_json(200, {"ok": True, "service": "apphub"})
                return
            if path == "/v1/catalog":
                share = self.publishing.resource_authorize(self._bearer_token())
                page_raw = (query.get("page") or ["1"])[0]
                size_raw = (query.get("page_size") or ["50"])[0]
                try:
                    page = int(page_raw)
                    page_size = int(size_raw)
                except (TypeError, ValueError) as exc:
                    raise ResourceError(400, "bad_request", "page / page_size 必须是整数") from exc
                payload = self.publishing.resource_catalog(
                    share, page=page, page_size=page_size
                )
                self._send_json(200, payload)
                return
            if path.startswith("/v1/packages/"):
                digest = path[len("/v1/packages/") :].strip("/")
                share = self.publishing.resource_authorize(self._bearer_token())
                item, file_path = self.publishing.resource_package(share, digest)
                self._serve_package(item, file_path, head_only=head_only)
                return
            self._send_json(
                404, {"ok": False, "code": "not_found", "message": f"未知路径：{path}"}
            )
        except ResourceError as exc:
            self._send_error(exc)
        except Exception as exc:  # noqa: BLE001 - 入站兜底，不让单个请求打断监听线程
            self._send_json(
                500, {"ok": False, "code": "internal", "message": f"服务内部错误：{exc}"}
            )

    def _serve_package(self, item, file_path, *, head_only: bool) -> None:
        try:
            total = int(file_path.stat().st_size)
        except OSError as exc:
            raise ResourceError(404, "not_found", "发布快照文件不存在或已被清理") from exc

        range_header = self.headers.get("Range") or ""
        status = 200
        start, end = 0, total - 1
        extra_headers: dict[str, str] = {}
        if range_header:
            parsed = _parse_range(range_header, total)
            if parsed is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed
            status = 206
            extra_headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        length = max(0, end - start + 1) if total > 0 else 0

        digest = item.digest
        self.publishing.acquire_reader(digest)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.send_header("ETag", f'"{digest}"')
            if item.filename:
                self.send_header(
                    "Content-Disposition", f'attachment; filename="{item.filename}"'
                )
            for key, value in extra_headers.items():
                self.send_header(key, value)
            self.end_headers()
            if head_only or length <= 0:
                return
            with file_path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(STREAM_CHUNK, remaining))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
                    remaining -= len(chunk)
        finally:
            self.publishing.release_reader(digest)

    # ------------------------------------------------------------ POST

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        if path != "/v1/uploads":
            self._send_json(
                404, {"ok": False, "code": "not_found", "message": f"未知路径：{path}"}
            )
            return
        try:
            share = self.publishing.resource_authorize(self._bearer_token())
            # 先看声明长度再读 body：超限的请求不必先读进内存
            declared = (self.headers.get("Content-Length") or "").strip()
            if not declared.isdigit():
                raise ResourceError(411, "bad_request", "缺少合法的 Content-Length")
            size = int(declared)
            max_bytes = int(getattr(self.publishing, "max_upload_bytes", 0) or 0)
            if max_bytes and size > max_bytes:
                self.close_connection = True
                raise ResourceError(413, "too_large", "上传包超过大小上限")
            body = self.rfile.read(size) if size else b""
            raw_meta = (self.headers.get("X-App-Meta") or "").strip()
            if not raw_meta:
                raise ResourceError(400, "bad_request", "缺少 X-App-Meta 头")
            try:
                decoded = base64.b64decode(raw_meta, validate=True)
                meta = json.loads(decoded.decode("utf-8"))
            except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
                raise ResourceError(
                    400, "bad_request", "X-App-Meta 必须是 base64 编码的 JSON"
                ) from exc
            if not isinstance(meta, dict):
                raise ResourceError(400, "bad_request", "X-App-Meta 必须是 JSON 对象")
            result = self.publishing.resource_upload(share, meta, body)
            self._send_json(200, result)
        except ResourceError as exc:
            self._send_error(exc)
        except Exception as exc:  # noqa: BLE001
            self._send_json(
                500, {"ok": False, "code": "internal", "message": f"服务内部错误：{exc}"}
            )

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def _method_not_allowed(self) -> None:
        self._send_json(
            405, {"ok": False, "code": "method_not_allowed", "message": "不支持的请求方法"}
        )


class RepositoryHttpServer:
    """资源服务监听句柄：`start()` 绑定端口并起后台线程，`stop()` 关停并等待线程退出。"""

    def __init__(self, publishing, *, host: str = "127.0.0.1", port: int = 0) -> None:
        self._publishing = publishing
        self._host = str(host or "127.0.0.1")
        self._port = int(port)
        self._httpd: _ExclusiveThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._httpd is not None

    @property
    def host(self) -> str:
        if self._httpd is not None:
            return str(self._httpd.server_address[0])
        return self._host

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._port

    def start(self) -> None:
        if self._httpd is not None:
            return
        httpd = _ExclusiveThreadingHTTPServer((self._host, self._port), _RepositoryHandler)
        httpd.publishing = self._publishing  # type: ignore[attr-defined]
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.1},
            name=f"apphub-resource-{httpd.server_address[1]}",
            daemon=True,
        )
        thread.start()
        self._httpd = httpd
        self._thread = thread
        self._host = str(httpd.server_address[0])
        self._port = int(httpd.server_address[1])

    def stop(self) -> None:
        httpd, thread = self._httpd, self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:  # noqa: BLE001 - 关停尽力而为，别把调用方卡死
                pass
            try:
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
