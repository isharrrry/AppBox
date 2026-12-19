"""资源上报线程：按周期把资源快照推给资源接收端（HTTP 心跳接口）。

失败只记状态与日志，**不抛出**：上报是旁路，不能反过来把控制台的起停拖挂。
配置在 `ResourceSettings` 里，线程每轮都重读，所以界面上改开关/周期立即生效。
"""

import json
import logging
import threading
import time
import urllib.error
import urllib.request

from .resource import build_payload

logger = logging.getLogger("apphub.resource")

POST_TIMEOUT_S = 5.0


class ResourceReportError(Exception):
    """上报被对方拒绝或响应不可解析。"""


class ResourceReporter:
    """一个后台线程 + 一份可查的上报状态。"""

    def __init__(self, *, settings, probe, extensions) -> None:
        self._settings = settings
        self._probe = probe
        self._extensions = extensions
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict = {
            "running": False,
            "last_at": None,
            "last_ok": None,
            "last_error": "",
            "ok": 0,
            "fail": 0,
            "consecutive_failures": 0,
            "last_target": "",
        }

    # ------------------------------------------------------------ 生命周期

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="apphub-resource", daemon=True)
            self._thread.start()
            self._state["running"] = True
            logger.info("资源上报线程已启动（enabled=%s）", self._settings.get().enabled)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            thread, self._thread = self._thread, None
            self._state["running"] = False
        if thread is not None:
            thread.join(timeout=3)

    def state(self) -> dict:
        with self._lock:
            return dict(self._state)

    def preview(self) -> dict:
        """即将上报的 payload（不发）；界面拿它显示「资源情况」。"""
        config = self._settings.get()
        return build_payload(config, self._probe(), self._extensions())

    # ------------------------------------------------------------ 上报

    def report_once(self, *, force: bool = False) -> dict:
        """上报一次；`force=True` 时即使开关关着也发（界面的「立即上报」）。"""
        config = self._settings.get()
        if not config.enabled and not force:
            return {"ok": False, "skipped": True, "message": "上报未开启"}
        if not config.token:
            return self._fail("未配置服务令牌（APPHUB_RESOURCE_TOKEN 或界面填写）")

        payload = build_payload(config, self._probe(), self._extensions())
        try:
            response = self._post(config, payload)
        except ResourceReportError as exc:
            return self._fail(str(exc))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return self._fail(f"连接失败：{exc}")

        with self._lock:
            self._state.update(
                last_at=time.time(),
                last_ok=True,
                last_error="",
                ok=self._state["ok"] + 1,
                consecutive_failures=0,
                last_target=config.url,
            )
        return {"ok": True, "node_id": payload["node_id"], "role": payload["role"], "data": response}

    def _fail(self, message: str) -> dict:
        with self._lock:
            self._state.update(
                last_at=time.time(),
                last_ok=False,
                last_error=message,
                fail=self._state["fail"] + 1,
                consecutive_failures=self._state["consecutive_failures"] + 1,
            )
        logger.warning("资源上报失败：%s", message)
        return {"ok": False, "message": message}

    @staticmethod
    def _post(config, payload: dict) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            config.url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Service-Token": config.token,
            },
        )
        with urllib.request.urlopen(request, timeout=POST_TIMEOUT_S) as response:
            text = response.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(text)
        except ValueError:
            raise ResourceReportError(f"响应不是 JSON：{text[:120]}") from None
        if parsed.get("code") != 0:
            raise ResourceReportError(
                f"资源接收端拒绝（{parsed.get('code')}）：{parsed.get('message', '')}".strip()
            )
        return parsed.get("data") or {}

    # ------------------------------------------------------------ 内部

    def _loop(self) -> None:
        """1 秒粒度轮询配置：开了开关/改了周期最多 1 秒就生效，不用等一整个周期。

        原来用 `wait(interval)` 睡整段，界面上点开开关后要等最多 interval 才发第一条，
        看起来像「开了没反应」。
        """
        last_attempt = 0.0
        while not self._stop.is_set():
            config = self._settings.get()
            interval = max(1.0, config.interval_s)
            now = time.monotonic()
            if config.enabled and now - last_attempt >= interval:
                last_attempt = now
                self.report_once()
            self._stop.wait(1.0)
