"""呼叫状态机测试：拨出全流程、来电合并、挂断幂等。"""
import time

import pytest

from gateway.bus import EventBus
from gateway.calls import CallController, CallState
from gateway.modem import Modem
from gateway.store import Store
from tests.fake_serial import FakeSerial


@pytest.fixture
def stack():
    fake = FakeSerial()
    modem = Modem(port="fake", transport=fake)
    modem.open()
    store = Store()
    bus = EventBus(store, device_id="dev1")
    calls = CallController(modem, store, bus,
                           ring_merge_ms=300, clcc_poll_interval=0.2)
    events = []
    bus.subscribe(events.append)
    yield fake, modem, store, bus, calls, events
    modem.close()


def _wait_for(pred, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _event_names(events):
    return [e["name"] for e in events]


def test_dial_alerting_active_hangup(stack):
    fake, modem, store, bus, calls, events = stack
    fake.script("ATD", ["OK"])

    clcc_states = [
        ["+CLCC: 1,0,2,0,0", "OK"],   # dialing
        ["+CLCC: 1,0,3,0,0", "OK"],   # alerting
        ["+CLCC: 1,0,0,0,0", "OK"],   # active
        ["+CLCC: 1,0,0,0,0", "OK"],
    ]

    def clcc(cmd, n):
        return clcc_states[min(n - 1, len(clcc_states) - 1)]

    fake.script("AT+CLCC", clcc)
    fake.script("ATH", ["OK"])

    call_id = calls.dial("13800138000")
    assert calls.get_call(call_id).state == CallState.DIALING

    assert _wait_for(lambda: "call.alerting" in _event_names(events)), "未收到 alerting"
    assert _wait_for(lambda: "call.active" in _event_names(events)), "未收到 active"
    assert calls.get_call(call_id).state == CallState.ACTIVE

    # 对端挂断
    fake.inject("NO CARRIER")
    assert _wait_for(lambda: "call.ended" in _event_names(events)), "未收到 ended"
    ended = next(e for e in events if e["name"] == "call.ended")
    assert ended["session_id"] == call_id
    assert ended["body"]["cause"] == "no_carrier"
    assert calls.get_call(call_id) is None  # 已释放


def test_hangup_idempotent(stack):
    fake, modem, store, bus, calls, events = stack
    fake.script("ATD", ["OK"])
    fake.script("AT+CLCC", ["+CLCC: 1,0,0,0,0", "OK"])
    fake.script("ATH", ["OK"])
    call_id = calls.dial("13800138000")
    assert _wait_for(lambda: "call.active" in _event_names(events))
    calls.hangup(call_id)
    fake.inject("NO CARRIER")
    assert _wait_for(lambda: "call.ended" in _event_names(events))
    # 已结束后再 hangup：幂等，不抛错、不再发 ATH
    n_ath = fake.count_writes_containing("ATH")
    calls.hangup(call_id)
    assert fake.count_writes_containing("ATH") == n_ath


def test_incoming_call_merge_window(stack):
    fake, modem, store, bus, calls, events = stack
    # RING x2 + CLIP 在合并窗口内只产生一个 call.incoming，取最后一个号码
    fake.inject("RING")
    time.sleep(0.1)
    fake.inject('+CLIP: "13900139000",129')
    time.sleep(0.1)
    fake.inject("RING")
    time.sleep(0.1)
    fake.inject('+CLIP: "13900139001",129')
    assert _wait_for(lambda: "call.incoming" in _event_names(events))
    time.sleep(0.6)  # 再等一个窗口，确认无重复
    incoming = [e for e in events if e["name"] == "call.incoming"]
    assert len(incoming) == 1
    assert incoming[0]["body"]["peer"] == "13900139001"
    call_id = incoming[0]["session_id"]

    # 接听 -> ATA -> CLCC active
    fake.script("ATA", ["OK"])
    fake.script("AT+CLCC", ["+CLCC: 1,1,0,0,0", "OK"])
    fake.script("ATH", ["OK"])
    calls.answer(call_id)
    assert _wait_for(lambda: "call.active" in _event_names(events))
    assert calls.get_call(call_id).state == CallState.ACTIVE


def test_dial_while_busy_rejected(stack):
    fake, modem, store, bus, calls, events = stack
    fake.script("ATD", ["OK"])
    fake.script("AT+CLCC", ["+CLCC: 1,0,0,0,0", "OK"])
    calls.dial("13800138000")
    assert _wait_for(lambda: "call.active" in _event_names(events))
    with pytest.raises(Exception):
        calls.dial("13900139000")
    assert fake.count_writes_containing("ATD13900139000") == 0


def test_dtmf(stack):
    fake, modem, store, bus, calls, events = stack
    fake.script("ATD", ["OK"])
    fake.script("AT+CLCC", ["+CLCC: 1,0,0,0,0", "OK"])
    fake.script("AT+VTS", ["OK"])
    call_id = calls.dial("13800138000")
    assert _wait_for(lambda: "call.active" in _event_names(events))
    calls.dtmf(call_id, "5")
    assert fake.count_writes_containing('AT+VTS="5"') == 1
    with pytest.raises(Exception):
        calls.dtmf(call_id, "X")  # 非法按键
