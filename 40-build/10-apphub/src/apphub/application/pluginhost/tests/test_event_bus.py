"""EventBus：单调 seq、provider 桥接、诊断缓冲、订阅与异常隔离（Task 1.2）。"""

from __future__ import annotations

from apphub.application.pluginhost.event_bus import DIAG_CAPACITY, EventBus


class FakeProvider:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.fail = False

    def ingest(self, event: dict) -> None:
        if self.fail:
            raise RuntimeError("ingest 故障")
        self.events.append(event)

    def query(self, **kwargs):  # pragma: no cover - 仅满足 Protocol 形状
        return list(self.events)

    def clear(self):  # pragma: no cover
        count = len(self.events)
        self.events.clear()
        return count


def test_publish_seq_monotonic_and_fields():
    bus = EventBus()
    e1 = bus.publish(kind="service", text="启动", service_id="mod-a", source="svc", plugin_id="apphub-services")
    e2 = bus.publish(kind="service", text="停止", data={"code": 1}, level="warn")
    assert e1["seq"] == 1
    assert e2["seq"] == 2
    assert bus.seq == 2
    assert e1["kind"] == "service"
    assert e1["text"] == "启动"
    assert e1["service_id"] == "mod-a"
    assert e1["source"] == "svc"
    assert e1["plugin_id"] == "apphub-services"
    assert e1["level"] == "info"
    assert e1["data"] == {}
    assert e2["level"] == "warn"
    assert e2["data"] == {"code": 1}
    assert isinstance(e1["at"], float)
    # data 非 dict 时归一化为空对象，避免脏结构进入事件存储
    e3 = bus.publish(kind="k", text="t", data="not-dict")
    assert e3["data"] == {}
    assert e3["level"] == "info"  # 空 level 回退 info


def test_without_provider_goes_to_diagnostic_ring_buffer():
    bus = EventBus(diag_capacity=3)
    bus.publish(kind="k", text="1")
    bus.publish(kind="k", text="2")
    bus.publish(kind="k", text="3")
    bus.publish(kind="k", text="4")

    diag = bus.diagnostics(limit=10)
    assert [item["text"] for item in diag] == ["4", "3", "2"]  # 最新在前，容量 3 丢弃最旧
    assert [item["seq"] for item in diag] == [4, 3, 2]
    assert [item["text"] for item in bus.diagnostics(limit=2)] == ["4", "3"]


def test_default_diag_capacity_is_500():
    bus = EventBus()
    for index in range(DIAG_CAPACITY + 10):
        bus.publish(kind="k", text=str(index))
    diag = bus.diagnostics(limit=DIAG_CAPACITY + 100)
    assert len(diag) == DIAG_CAPACITY
    assert diag[0]["seq"] == DIAG_CAPACITY + 10
    assert diag[-1]["seq"] == 11


def test_with_provider_event_goes_to_ingest_not_diag():
    provider = FakeProvider()
    bus = EventBus(provider_resolver=lambda: provider)
    event = bus.publish(kind="service", text="hello", service_id="s1")
    assert provider.events == [event]
    assert bus.diagnostics() == []

    # 动态切换 provider：新事件只进新 provider
    provider2 = FakeProvider()
    bus.set_provider_resolver(lambda: provider2)
    second = bus.publish(kind="service", text="world")
    assert provider.events == [event]
    assert provider2.events == [second]
    assert bus.diagnostics() == []


def test_provider_ingest_exception_falls_back_to_diag_and_does_not_break_publish():
    provider = FakeProvider()
    provider.fail = True
    bus = EventBus(provider_resolver=lambda: provider)
    received: list[dict] = []
    bus.subscribe("p1", received.append)

    event = bus.publish(kind="service", text="虽然 ingest 失败也要发出去")
    assert event["seq"] == 1
    assert received == [event]
    assert bus.diagnostics()[0]["seq"] == 1


def test_provider_resolver_exception_falls_back_to_diag():
    def broken_resolver():
        raise RuntimeError("解析 provider 失败")

    bus = EventBus(provider_resolver=broken_resolver)
    event = bus.publish(kind="k", text="t")
    assert event["seq"] == 1
    assert bus.diagnostics()[0]["seq"] == 1


def test_subscribe_unsubscribe_and_owner_removal():
    bus = EventBus()
    got_a: list[dict] = []
    got_b: list[dict] = []
    sub_a1 = bus.subscribe("owner-a", got_a.append)
    sub_a2 = bus.subscribe("owner-a", lambda e: got_a.append({**e, "second": True}))
    bus.subscribe("owner-b", got_b.append)
    assert sub_a1 != sub_a2

    bus.publish(kind="k", text="1")
    assert len(got_a) == 2
    assert len(got_b) == 1

    bus.unsubscribe(sub_a1)
    bus.publish(kind="k", text="2")
    assert len(got_a) == 3
    assert len(got_b) == 2

    # remove_owner 只撤掉该 owner 的订阅，不影响其他 owner
    bus.remove_owner("owner-a")
    bus.publish(kind="k", text="3")
    assert len(got_a) == 3
    assert len(got_b) == 3

    # 退订不存在的 id 是幂等的
    bus.unsubscribe(99999)


def test_subscriber_exception_does_not_break_other_subscribers():
    bus = EventBus()
    got: list[int] = []

    def broken(_event):
        raise RuntimeError("订阅回调炸了")

    bus.subscribe("bad", broken)
    bus.subscribe("good", lambda event: got.append(event["seq"]))
    event = bus.publish(kind="k", text="t")
    assert event["seq"] == 1
    assert got == [1]
