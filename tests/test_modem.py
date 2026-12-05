"""Modem AT 会话测试：全部走 FakeSerial。"""
import threading
import time

import pytest

from gateway.modem import Modem, AtError, AtTimeout, AtCmsError
from tests.fake_serial import FakeSerial


@pytest.fixture
def fake():
    return FakeSerial()


@pytest.fixture
def modem(fake):
    m = Modem(port="fake", transport=fake)
    m.open()
    yield m
    m.close()


def test_execute_ok(modem, fake):
    fake.script("AT", ["OK"])
    assert modem.execute("AT", timeout=2) == ["OK"]


def test_execute_error(modem, fake):
    fake.script("AT+BAD", ["ERROR"])
    with pytest.raises(AtError):
        modem.execute("AT+BAD", timeout=2)


def test_execute_cms_error(modem, fake):
    fake.script("AT+CPMS", ["+CMS ERROR: 302"])
    with pytest.raises(AtCmsError):
        modem.execute("AT+CPMS", timeout=2)


def test_execute_timeout(modem, fake):
    fake.script("AT+CSQ", None)  # 永不响应
    with pytest.raises(AtTimeout):
        modem.execute("AT+CSQ", timeout=0.6)


def test_urc_dispatched_without_command(modem, fake):
    got = []
    modem.on_urc("RING", got.append)
    fake.inject("RING")
    deadline = time.time() + 3
    while not got and time.time() < deadline:
        time.sleep(0.05)
    assert got == ["RING"]


def test_urc_during_command_still_dispatched(modem, fake):
    """命令在飞时到达的 URC：既进 URC 总线，又不破坏命令响应。"""
    got = []
    modem.on_urc("+CMTI:", got.append)

    def responder(cmd, n):
        fake.inject('+CMTI: "ME",7')
        return ["+CSQ: 20,0", "OK"]

    fake.script("AT+CSQ", responder)
    lines = modem.execute("AT+CSQ", timeout=3)
    assert "+CSQ: 20,0" in lines and lines[-1] == "OK"
    deadline = time.time() + 3
    while not got and time.time() < deadline:
        time.sleep(0.05)
    assert got == ['+CMTI: "ME",7']


def test_send_pdu_prompt_flow(modem, fake):
    fake.pdu_response = ["+CMGW: 3", "OK"]
    lines = modem.send_pdu("AT+CMGW=10", "00112233445566778899", timeout=5)
    assert "+CMGW: 3" in lines and lines[-1] == "OK"
    written = fake.written_text()
    assert "AT+CMGW=10" in written
    assert "00112233445566778899" in written


def test_send_pdu_no_prompt_timeout(modem, fake):
    # 劫持 write：对 CMGW 不回 prompt
    orig_write = fake.write

    def no_prompt(data):
        if data.startswith(b"AT+CMGW"):
            fake.writes.append(data)
            return len(data)
        return orig_write(data)

    fake.write = no_prompt
    with pytest.raises(AtTimeout):
        modem.send_pdu("AT+CMGW=10", "0011", timeout=0.8)


def test_initialize_sequence(modem, fake):
    # 未注册脚本的命令默认回 OK；只需定制 CPIN
    fake.script("AT+CPIN?", ["+CPIN: READY", "OK"])
    info = modem.initialize()
    assert "READY" in " ".join(info["AT+CPIN?"])
    assert fake.count_writes_containing("AT+CMGF=0") == 1
    assert fake.count_writes_containing("AT+CNMI=2,1,0,1,0") == 1
