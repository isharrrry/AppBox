"""看门狗：把 `Supervisor.tick()` 变成可测的单轮 + 宿主线程。

线程本身是全平台一致的 `threading`，真正的平台差异在 adapters/platform/（进程与端口）
与 adapters/process.py（进程组/创建标志）里；本文件不出现 `sys.platform` 分支。

与 worker 的调度循环同一写法：**不写 `while True` 下判断**，线程里只负责
「等一个周期 → 调一次 tick → 吞掉异常继续」，判断全部在 `tick` 内。
"""

import logging
import threading
import time

logger = logging.getLogger("apphub.watchdog")


class WatchdogLoop:
    """防重入的单轮驱动：HTTP 手动触发与后台线程撞车时直接跳过。"""

    def __init__(self, *, supervisor, interval_s: float, clock=time.monotonic) -> None:
        self._supervisor = supervisor
        self._interval_s = max(0.5, float(interval_s))
        self._clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_tick_at: float | None = None

    # ------------------------------------------------------------- 单轮

    def tick(self) -> dict:
        """跑一轮；上一轮未结束直接返回 busy，不排队不重入。"""
        if not self._lock.acquire(blocking=False):
            return {"changed": [], "watchdog": [], "errors": [], "busy": True}
        try:
            result = self._supervisor.tick()
            result["busy"] = False
            self._last_tick_at = self._clock()
            return result
        finally:
            self._lock.release()

    # ------------------------------------------------------------- 线程

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="apphub-watchdog", daemon=True)
        self._thread.start()
        logger.info("看门狗线程已启动，周期 %.1fs", self._interval_s)

    def stop(self, *, timeout_s: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout_s)
        self._thread = None
        logger.info("看门狗线程已停止")

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def last_tick_at(self) -> float | None:
        return self._last_tick_at

    @property
    def interval_s(self) -> float:
        return self._interval_s

    def set_interval(self, interval_s: float) -> float:
        """改周期：下一轮等待就按新值，不必重启线程。

        正在跑的那一轮不受影响（`tick` 不会被打断），所以最坏情况是「多等一个旧周期」。
        """
        self._interval_s = max(0.5, float(interval_s))
        logger.info("看门狗周期改为 %.1fs（下一轮生效）", self._interval_s)
        return self._interval_s

    def _run(self) -> None:
        while not self._stop.wait(self._interval_s):
            try:
                self.tick()
            except Exception:  # 单轮异常不能让值守整体停摆
                logger.exception("看门狗单轮异常，下一轮继续")
