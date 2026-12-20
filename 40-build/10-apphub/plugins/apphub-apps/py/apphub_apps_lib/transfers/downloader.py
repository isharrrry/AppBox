"""下载执行器：流式写 `.part`、Range 续传校验、节流进度与速度。

刻意不依赖 requests：标准库 urllib 足够覆盖本机/HTTP 假源与 Range 测试。
线程控制通过 `DownloadControl` 的事件 + 数据库状态轮询完成，因此：
- pause() 可以立刻打断事件；
- 进程重启后数据库里的 paused 状态也能被识别并保存断点；
- 取消与安装提交由上层 TransferService 的任务锁互斥。
"""

from __future__ import annotations

import http.client
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from apphub.application.shared.urls import ascii_http_url

from ..outbound.safe_http import open_safe_url

USER_AGENT = "apphub/0.1"
DEFAULT_TIMEOUT = 15.0
CHUNK_SIZE = 64 * 1024

_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


@dataclass
class DownloadControl:
    """每个任务一份的线程控制事件。"""

    pause_event: threading.Event = field(default_factory=threading.Event)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    stop_event: threading.Event = field(default_factory=threading.Event)


@dataclass
class DownloadOutcome:
    status: str  # completed | paused | canceled | error
    received: int = 0
    total: int = 0
    etag: str = ""
    error: str = ""
    note: str = ""


def _parse_content_range(value: str) -> tuple[int, int, int | None] | None:
    match = _CONTENT_RANGE_RE.search(str(value or ""))
    if not match:
        return None
    start = int(match.group(1))
    end = int(match.group(2))
    total = None if match.group(3) == "*" else int(match.group(3))
    if end < start or (total is not None and end >= total):
        return None
    return start, end, total


def _content_total(headers: dict, expected_total: int) -> int:
    raw = str(headers.get("content-length") or "").strip()
    if raw.isdigit():
        return int(raw)
    return int(expected_total or 0)


def _resolve_url(url: str) -> tuple[str, str | Path]:
    text = str(url or "").strip()
    if text.lower().startswith(("http://", "https://")):
        return "http", text
    if text.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(text)
        raw = urllib.parse.unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:", raw):
            raw = raw[1:]
        return "local", Path(raw)
    if "://" not in text:
        return "local", Path(text).expanduser()
    return "http", text


def _truncate(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


class _ProgressReporter:
    """按时间窗计算速度并节流回调，避免每 64KB 都写一次数据库。"""

    def __init__(
        self,
        callback: Callable[[int, int, float], None] | None,
        *,
        received: int,
        total: int,
        interval: float,
    ) -> None:
        self._callback = callback
        self._interval = max(0.01, float(interval))
        self._total = int(total or 0)
        self._now = time.monotonic()
        self._last_emit = 0.0
        self._samples: list[tuple[float, int]] = [(self._now, int(received))]

    def update(self, received: int, total: int, *, force: bool = False) -> None:
        if self._callback is None:
            return
        now = time.monotonic()
        if not force and now - self._last_emit < self._interval:
            return
        self._total = int(total or 0)
        self._samples.append((now, int(received)))
        # 保留最近 1.5 秒的速度窗口
        cutoff = now - 1.5
        while len(self._samples) > 2 and self._samples[0][0] < cutoff:
            self._samples.pop(0)
        old_time, old_bytes = self._samples[0]
        elapsed = now - old_time
        speed = (int(received) - old_bytes) / elapsed if elapsed > 0 else 0.0
        self._last_emit = now
        self._callback(int(received), self._total, max(0.0, speed))


def _stop_reason(control: DownloadControl, poll_state) -> str:
    if control.cancel_event.is_set():
        return "canceled"
    if control.pause_event.is_set():
        return "paused"
    if control.stop_event.is_set():
        return "paused"
    return ""


def _download_local(
    source: Path,
    part_path: Path,
    *,
    control: DownloadControl,
    poll_state,
    expected_total: int,
    progress_cb,
    progress_interval: float,
    chunk_size: int,
) -> DownloadOutcome:
    if not source.is_file():
        return DownloadOutcome(status="error", error=f"本地文件不存在：{source}")
    total = source.stat().st_size
    part_path.parent.mkdir(parents=True, exist_ok=True)
    offset = part_path.stat().st_size if part_path.exists() else 0
    if offset > total:
        _truncate(part_path)
        offset = 0
    received = offset
    reporter = _ProgressReporter(
        progress_cb, received=received, total=total, interval=progress_interval
    )
    reporter.update(received, total, force=True)
    last_poll = 0.0
    try:
        with source.open("rb") as src, part_path.open(
            "ab" if offset else "wb", buffering=0
        ) as dst:
            src.seek(offset)
            while True:
                now = time.monotonic()
                if now - last_poll >= 0.1:
                    last_poll = now
                    state = _poll_state_safe(poll_state)
                    if state == "canceled":
                        return DownloadOutcome(status="canceled", received=received, total=total)
                    if state == "paused":
                        return DownloadOutcome(status="paused", received=received, total=total)
                reason = _stop_reason(control, poll_state)
                if reason:
                    return DownloadOutcome(status=reason, received=received, total=total)
                chunk = src.read(chunk_size)
                if not chunk:
                    break
                reason = _stop_reason(control, poll_state)
                if reason:
                    return DownloadOutcome(status=reason, received=received, total=total)
                dst.write(chunk)
                received += len(chunk)
                reporter.update(received, total)
    except OSError as exc:
        return DownloadOutcome(
            status="error", received=received, total=total, error=f"读取本地文件失败：{exc}"
        )
    reporter.update(received, total, force=True)
    return DownloadOutcome(status="completed", received=received, total=total or received)


def _poll_state_safe(poll_state) -> str:
    if poll_state is None:
        return ""
    try:
        return str(poll_state() or "")
    except Exception:  # noqa: BLE001 - 状态轮询失败不影响下载判断
        return ""


def download_file(
    *,
    url: str,
    part_path: Path,
    target_path: Path | None = None,
    control: DownloadControl | None = None,
    poll_state: Callable[[], str] | None = None,
    expected_total: int = 0,
    etag: str = "",
    token: str = "",
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    chunk_size: int = CHUNK_SIZE,
    progress_interval: float = 0.2,
    progress_cb: Callable[[int, int, float], None] | None = None,
) -> DownloadOutcome:
    """下载 `url` 到 `part_path`（支持暂停后 Range 续传）。"""
    control = control or DownloadControl()
    part = Path(part_path)
    kind, resolved = _resolve_url(url)
    if kind == "local":
        return _download_local(
            Path(resolved),
            part,
            control=control,
            poll_state=poll_state,
            expected_total=expected_total,
            progress_cb=progress_cb,
            progress_interval=progress_interval,
            chunk_size=chunk_size,
        )
    http_url = str(resolved)
    part.parent.mkdir(parents=True, exist_ok=True)
    offset = part.stat().st_size if part.exists() else 0
    note = ""
    etag_value = str(etag or "")
    total = 0
    response = None
    extra_headers = {
        str(key): str(value)
        for key, value in (headers or {}).items()
        if str(key).strip()
        and str(value)
        and str(key).strip().lower()
        not in (
            "user-agent",
            "accept-encoding",
            "range",
            "if-range",
            # 显式 token 优先；没有 token 时允许 dws 签名头自带的 Authorization 透传。
            *(("authorization",) if token else ()),
        )
    }

    # 最多两次：首次带 Range，若服务端忽略/范围无效则从 0 重下一次。
    for attempt in range(3):
        request_headers = {
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "identity",
            **extra_headers,
        }
        if offset > 0:
            request_headers["Range"] = f"bytes={offset}-"
            if etag_value:
                request_headers["If-Range"] = etag_value
        request = urllib.request.Request(
            ascii_http_url(http_url), headers=request_headers, method="GET"
        )
        if token:
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        try:
            response = open_safe_url(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 416 and offset > 0:
                offset = 0
                _truncate(part)
                note = "源不支持当前范围的断点续传，已从头重新下载"
                continue
            if exc.code in (401, 403):
                return DownloadOutcome(
                    status="error",
                    error=f"认证失败（HTTP {exc.code}）：请检查资源令牌或权限",
                    received=offset,
                    total=0,
                )
            return DownloadOutcome(
                status="error",
                error=f"下载失败（HTTP {exc.code}）：{exc.reason}",
                received=offset,
                total=0,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            return DownloadOutcome(
                status="error",
                error=f"无法下载：{reason}",
                received=offset,
                total=0,
            )

        status = int(getattr(response, "status", 200) or 200)
        resp_headers = {k.lower(): v for k, v in response.headers.items()}
        if offset > 0:
            if status == 206:
                parsed_range = _parse_content_range(resp_headers.get("content-range", ""))
                if parsed_range is None or parsed_range[0] != offset:
                    response.close()
                    offset = 0
                    _truncate(part)
                    note = "206 Content-Range 校验失败，已从头重新下载"
                    continue
                if parsed_range[1] < parsed_range[0]:
                    response.close()
                    offset = 0
                    _truncate(part)
                    note = "206 Content-Range 范围无效，已从头重新下载"
                    continue
                resp_etag = resp_headers.get("etag") or ""
                if etag_value and resp_etag and resp_etag != etag_value:
                    response.close()
                    offset = 0
                    _truncate(part)
                    note = "源内容版本已变化，已从头重新下载"
                    etag_value = resp_etag
                    continue
                if parsed_range[2] is not None:
                    total = int(parsed_range[2])
                else:
                    total = offset + _content_total(resp_headers, 0)
                etag_value = resp_etag or etag_value
                break
            if status == 200:
                # 服务端忽略 Range：禁止把整包追加到半包后面，必须从头重下。
                offset = 0
                _truncate(part)
                note = "源不支持断点续传，已从头重新下载"
                total = _content_total(resp_headers, expected_total)
                etag_value = resp_headers.get("etag") or etag_value
                break
            response.close()
            return DownloadOutcome(
                status="error",
                error=f"下载返回异常状态：HTTP {status}",
                received=offset,
                total=0,
            )
        else:
            if status not in (200, 206):
                response.close()
                return DownloadOutcome(
                    status="error",
                    error=f"下载返回异常状态：HTTP {status}",
                    received=0,
                    total=0,
                )
            if status == 206:
                parsed_range = _parse_content_range(resp_headers.get("content-range", ""))
                if parsed_range is None or parsed_range[0] != 0:
                    response.close()
                    return DownloadOutcome(
                        status="error",
                        error="206 Content-Range 校验失败",
                        received=0,
                        total=0,
                    )
                total = (
                    int(parsed_range[2])
                    if parsed_range[2] is not None
                    else _content_total(resp_headers, expected_total)
                )
            else:
                total = _content_total(resp_headers, expected_total)
            etag_value = resp_headers.get("etag") or ""
            break

    if response is None:
        return DownloadOutcome(
            status="error", error="下载请求未能建立连接", received=offset, total=0
        )

    received = offset
    reporter = _ProgressReporter(
        progress_cb, received=received, total=total, interval=progress_interval
    )
    reporter.update(received, total, force=True)
    last_poll = 0.0
    reader = getattr(response, "read1", None) or response.read
    try:
        with part.open("ab" if offset > 0 else "wb", buffering=0) as handle:
            while True:
                now = time.monotonic()
                if now - last_poll >= 0.1:
                    last_poll = now
                    state = _poll_state_safe(poll_state)
                    if state == "canceled":
                        return DownloadOutcome(
                            status="canceled", received=received, total=total, etag=etag_value
                        )
                    if state == "paused":
                        return DownloadOutcome(
                            status="paused",
                            received=received,
                            total=total,
                            etag=etag_value,
                            note=note,
                        )
                reason = _stop_reason(control, poll_state)
                if reason:
                    return DownloadOutcome(
                        status=reason,
                        received=received,
                        total=total,
                        etag=etag_value,
                        note=note,
                    )
                try:
                    chunk = reader(chunk_size)
                except (http.client.IncompleteRead, socket.timeout, TimeoutError, OSError) as exc:
                    reason = _stop_reason(control, poll_state)
                    if reason:
                        return DownloadOutcome(
                            status=reason,
                            received=received,
                            total=total,
                            etag=etag_value,
                            note=note,
                        )
                    # 有些服务端用 IncompleteRead 返回已读部分；先判断是否已收全。
                    partial = getattr(exc, "partial", b"") or b""
                    if partial:
                        handle.write(partial)
                        received += len(partial)
                        reporter.update(received, total)
                    if total and received >= total:
                        break
                    return DownloadOutcome(
                        status="error",
                        received=received,
                        total=total,
                        etag=etag_value,
                        error=f"下载中断：{exc}",
                        note=note,
                    )
                if not chunk:
                    break
                reason = _stop_reason(control, poll_state)
                if reason:
                    return DownloadOutcome(
                        status=reason,
                        received=received,
                        total=total,
                        etag=etag_value,
                        note=note,
                    )
                handle.write(chunk)
                received += len(chunk)
                reporter.update(received, total)
    finally:
        try:
            response.close()
        except Exception:  # noqa: BLE001
            pass

    reason = _stop_reason(control, poll_state)
    if reason:
        return DownloadOutcome(
            status=reason,
            received=received,
            total=total,
            etag=etag_value,
            note=note,
        )
    if total and received < total:
        return DownloadOutcome(
            status="error",
            received=received,
            total=total,
            etag=etag_value,
            error=f"下载不完整：已收 {received} / {total} 字节",
            note=note,
        )
    if total == 0:
        total = received
    reporter.update(received, total, force=True)
    return DownloadOutcome(
        status="completed",
        received=received,
        total=total,
        etag=etag_value,
        note=note,
    )


__all__ = [
    "DownloadControl",
    "DownloadOutcome",
    "download_file",
    "CHUNK_SIZE",
]
