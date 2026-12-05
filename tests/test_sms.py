"""短信服务测试：OTP 提取、dry-run 发送、分段重组。"""
import time

import pytest

from gateway.bus import EventBus
from gateway.modem import Modem
from gateway.sms import SmsService, extract_otp
from gateway.store import Store
from tests.fake_serial import FakeSerial


@pytest.fixture
def stack():
    fake = FakeSerial()
    modem = Modem(port="fake", transport=fake)
    modem.open()
    store = Store()
    bus = EventBus(store, device_id="dev1")
    sms = SmsService(modem, store, bus, dry_run=True)
    yield fake, modem, store, bus, sms
    modem.close()


# ---- OTP ----
@pytest.mark.parametrize("text,expected,conf_min", [
    ("您的验证码是 483920，请勿泄露给他人", "483920", 0.8),
    ("【淘宝】验证码 123456，用于登录", "123456", 0.8),
    ("Your verification code is 998877", "998877", 0.8),
    ("OTP: 4321. Do not share.", "4321", 0.8),
    ("动态密码 567890，5分钟内有效", "567890", 0.8),
    ("尾号 4839 的银行卡消费", "4839", 0.0),   # 排除上下文 -> 低置信
    ("订单金额 ¥123456.00 已支付", "123456", 0.0),  # 金额排除：仍提取但置信度低
    ("今天天气不错", None, 0.0),
    ("会议室 302 见", None, 0.0),  # 3 位数字不够格 -> 不提取
])
def test_extract_otp(text, expected, conf_min):
    code, conf = extract_otp(text)
    assert code == expected
    if expected:
        assert conf >= conf_min
    else:
        assert conf == 0.0


def test_otp_picks_first_with_context():
    code, conf = extract_otp("验证码 112233，订单号 99887766 请核对")
    assert code == "112233"
    assert conf == 0.5  # 0.5+0.35(上下文)-0.4(订单排除)+0.05(6位)


# ---- 发送（dry-run） ----
def test_send_dry_run(stack):
    fake, modem, store, bus, sms = stack
    fake.pdu_response = ["+CMGW: 7", "OK"]
    events = []
    bus.subscribe(events.append)

    result = sms.send("+8613800138000", "hi", client_message_id="m1")
    assert result["dry_run"] is True
    assert result["refs"] == ["STORED:7"]
    assert fake.count_writes_containing("AT+CMGW=") == 1
    assert fake.count_writes_containing("AT+CMGS=") == 0  # dry-run 不真发
    names = [e["name"] for e in events]
    assert "sms.submitted" in names


def test_send_real_mode(stack):
    fake, modem, store, bus, sms = stack
    sms.dry_run = False
    fake.pdu_response = ["+CMGS: 42", "OK"]
    result = sms.send("+8613800138000", "hi")
    assert result["dry_run"] is False
    assert result["refs"] == ["42"]
    assert fake.count_writes_containing("AT+CMGS=") == 1


# ---- 接收与分段重组 ----
SEG1 = "004004812143000062011080021323020500030A02018242"  # "AB"
SEG2 = "004004812143000062011080021323020500030A02028644"  # "CD"


def _cmgr_script(pdu_hex):
    def responder(cmd, n):
        return [f"+CMGR: 0,,{len(pdu_hex) // 2}", pdu_hex, "OK"]
    return responder


def _wait_for(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_receive_single_sms(stack):
    fake, modem, store, bus, sms = stack
    events = []
    bus.subscribe(events.append)
    # 发件人 "1234"，正文 "Hi"
    fake.script("AT+CMGR=1", _cmgr_script("00000481214300006201108002132302C834"))
    fake.inject('+CMTI: "ME",1')
    assert _wait_for(lambda: any(e["name"] == "sms.received" for e in events))
    evt = next(e for e in events if e["name"] == "sms.received")
    assert evt["body"]["peer"] == "1234"
    assert evt["body"]["body"] == "Hi"


def test_receive_multipart_reassembly(stack):
    fake, modem, store, bus, sms = stack
    events = []
    bus.subscribe(events.append)
    fake.script("AT+CMGR=2", _cmgr_script(SEG1))
    fake.script("AT+CMGR=3", _cmgr_script(SEG2))
    # 乱序到达也应重组
    fake.inject('+CMTI: "ME",3')
    fake.inject('+CMTI: "ME",2')
    assert _wait_for(lambda: any(e["name"] == "sms.received" for e in events))
    evt = next(e for e in events if e["name"] == "sms.received")
    assert evt["body"]["body"] == "ABCD"
    # 分段已清理
    assert store.get_segments("1234", 10, 2) == []


def test_duplicate_cmti_ignored(stack):
    fake, modem, store, bus, sms = stack
    events = []
    bus.subscribe(events.append)
    fake.script("AT+CMGR=1", _cmgr_script("00000481214300006201108002132302C834"))
    fake.inject('+CMTI: "ME",1')
    fake.inject('+CMTI: "ME",1')  # 重复 URC
    time.sleep(1.0)
    received = [e for e in events if e["name"] == "sms.received"]
    assert len(received) == 1
    assert fake.count_writes_containing("AT+CMGR=1") == 1
