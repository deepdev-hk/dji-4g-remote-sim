"""信令服务测试：鉴权、命令幂等、断线补事件。"""
import json
import time

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from gateway.bus import EventBus
from gateway.calls import CallController
from gateway.modem import Modem
from gateway.signaling import SignalingServer
from gateway.sms import SmsService
from gateway.store import Store
from tests.fake_serial import FakeSerial


def _make_stack():
    fake = FakeSerial()
    modem = Modem(port="fake", transport=fake)
    modem.open()
    store = Store()
    bus = EventBus(store, device_id="dev1")
    sms = SmsService(modem, store, bus, dry_run=True)
    calls = CallController(modem, store, bus)
    return fake, modem, store, bus, sms, calls


async def _recv_until(ws, pred, timeout=5.0):
    """收消息直到 pred 命中（事件与 ack 可能乱序到达）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = json.loads(await ws.recv())
        if pred(msg):
            return msg
    raise TimeoutError("recv_until 超时")


async def _auth(ws, token="secret", last_seq=0):
    await ws.send(json.dumps({"v": 1, "type": "command", "name": "auth",
                              "id": "auth-1",
                              "body": {"token": token, "last_seq": last_seq}}))
    return await _recv_until(ws, lambda m: m["name"] == "device.snapshot")


async def test_unauth_first_message_rejected():
    fake, modem, store, bus, sms, calls = _make_stack()
    server = SignalingServer("127.0.0.1", 18765, "secret", sms, calls, store, bus, "dev1")
    await server.start()
    try:
        async with connect("ws://127.0.0.1:18765") as ws:
            await ws.send(json.dumps({"v": 1, "type": "command",
                                      "name": "sms.send", "id": "x",
                                      "body": {"to": "1", "body": "hi"}}))
            err = json.loads(await ws.recv())
            assert err["type"] == "error" and err["body"]["code"] == "auth_required"
            with pytest.raises(ConnectionClosed):
                await ws.recv()
    finally:
        await server.stop()
        modem.close()


async def test_wrong_token_rejected():
    fake, modem, store, bus, sms, calls = _make_stack()
    server = SignalingServer("127.0.0.1", 18766, "secret", sms, calls, store, bus, "dev1")
    await server.start()
    try:
        async with connect("ws://127.0.0.1:18766") as ws:
            await ws.send(json.dumps({"v": 1, "type": "command", "name": "auth",
                                      "id": "a", "body": {"token": "wrong"}}))
            err = json.loads(await ws.recv())
            assert err["body"]["code"] == "auth_failed"
    finally:
        await server.stop()
        modem.close()


async def test_auth_snapshot_and_sms_idempotent():
    fake, modem, store, bus, sms, calls = _make_stack()
    fake.pdu_response = ["+CMGW: 7", "OK"]
    server = SignalingServer("127.0.0.1", 18767, "secret", sms, calls, store, bus, "dev1")
    await server.start()
    try:
        async with connect("ws://127.0.0.1:18767") as ws:
            snap = await _auth(ws)
            assert snap["type"] == "event"
            assert snap["body"]["device_id"] == "dev1"
            assert snap["body"]["server_seq"] >= 0

            cmd = {"v": 1, "type": "command", "name": "sms.send", "id": "cmd-1",
                   "body": {"to": "+8613800138000", "body": "hi",
                            "client_message_id": "m1"}}
            await ws.send(json.dumps(cmd))
            ack1 = await _recv_until(ws, lambda m: m["type"] == "ack")
            assert ack1["name"] == "sms.send"
            assert ack1["body"]["dry_run"] is True
            n_writes = len(fake.writes)

            # 同一命令 id 重发：直接返回缓存，不再执行 AT
            await ws.send(json.dumps(cmd))
            ack2 = await _recv_until(ws, lambda m: m["type"] == "ack")
            assert ack2["body"] == ack1["body"]
            assert len(fake.writes) == n_writes
    finally:
        await server.stop()
        modem.close()


async def test_missed_events_resync():
    fake, modem, store, bus, sms, calls = _make_stack()
    server = SignalingServer("127.0.0.1", 18768, "secret", sms, calls, store, bus, "dev1")
    await server.start()
    try:
        async with connect("ws://127.0.0.1:18768") as ws:
            snap = await _auth(ws)
            base_seq = snap["body"]["server_seq"]
        # 断线期间产生事件
        bus.emit("test.ping", {"n": 1})
        bus.emit("test.ping", {"n": 2})
        async with connect("ws://127.0.0.1:18768") as ws2:
            await _auth(ws2, last_seq=base_seq)
            e1 = await _recv_until(ws2, lambda m: m["name"] == "test.ping"
                                   and m["body"]["n"] == 1)
            e2 = await _recv_until(ws2, lambda m: m["name"] == "test.ping"
                                   and m["body"]["n"] == 2)
            assert e1["seq"] < e2["seq"]
    finally:
        await server.stop()
        modem.close()
