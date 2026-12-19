"""MemoryStore 的事件出口（event_listener）：写完后通知、异常吞掉不影响起停。"""

from apphub_services_lib.outbound.memory_store import MemoryStore


def test_event_listener_receives_event_after_buffer_write():
    seen: list[tuple[str, str, str]] = []
    store = MemoryStore(event_listener=lambda sid, kind, text: seen.append((sid, kind, text)))
    store.event("demo-web", "start", "已拉起")

    assert seen == [("demo-web", "start", "已拉起")]
    # 自身 deque 仍然完整（监听方不影响原有语义）
    events = store.events(service_id="demo-web")
    assert len(events) == 1
    assert events[0]["kind"] == "start"
    assert events[0]["text"] == "已拉起"


def test_event_listener_exception_is_swallowed_and_event_still_stored():
    calls: list[str] = []

    def _boom(sid, kind, text):
        calls.append(kind)
        raise RuntimeError("事件总线挂了")

    store = MemoryStore(event_listener=_boom)
    # 不抛异常：发事件是旁路，不能拖垮起停动作
    store.event("demo-web", "stop", "已停止")

    assert calls == ["stop"]
    assert len(store.events()) == 1
