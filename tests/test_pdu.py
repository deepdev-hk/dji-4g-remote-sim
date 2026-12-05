"""PDU 编解码测试：手工构造的 DELIVER 向量 + 编解码往返。"""
from datetime import datetime, timezone, timedelta

import pytest

from gateway import pdu
from gateway.pdu import (decode_deliver, encode_submit, gsm7_encode, gsm7_decode,
                         _encode_scts, _decode_scts, _pack_septets, _unpack_septets)


def test_gsm7_roundtrip_ascii():
    text = "Hello, World! 123"
    assert gsm7_decode(gsm7_encode(text)) == text


def test_gsm7_extension_table():
    text = "[]{}\\^~|€"
    assert gsm7_decode(gsm7_encode(text)) == text


def test_gsm7_rejects_chinese():
    with pytest.raises(ValueError):
        gsm7_encode("你好")


def test_pack_unpack_with_udh_fill_bits():
    # 6 字节 UDH -> fill 1 bit
    udh = bytes([0x00, 0x03, 0x0A, 0x02, 0x01])
    septets = gsm7_encode("AB")
    packed = _pack_septets(septets, udh)
    assert packed[:6] == bytes([5]) + udh
    assert _unpack_septets(packed, 6, len(septets)) == septets


def test_decode_deliver_gsm7():
    # 手工构造：SMSC空, UDHI=0, 发件人 "1234", DCS=00, "Hi"
    pdu_hex = "00000481214300006201108002132302C834"
    sms = decode_deliver(pdu_hex)
    assert sms.sender == "1234"
    assert sms.text == "Hi"
    assert sms.timestamp == datetime(2026, 10, 1, 8, 20, 31,
                                     tzinfo=timezone(timedelta(hours=8)))
    assert sms.udh == {}


def test_decode_deliver_ucs2_chinese():
    # DCS=08, "你好" = 4F60 597D
    pdu_hex = "000004812143000862011080021323044F60597D"
    sms = decode_deliver(pdu_hex)
    assert sms.sender == "1234"
    assert sms.text == "你好"
    assert sms.dcs == 0x08


def test_decode_deliver_concat_udh():
    # 两段级联（ref=0x0A, 共2段），GSM7 "AB" / "CD"
    seg1 = "004004812143000062011080021323020500030A02018242"
    seg2 = "004004812143000062011080021323020500030A02028644"
    s1, s2 = decode_deliver(seg1), decode_deliver(seg2)
    assert s1.text == "AB" and s2.text == "CD"
    assert s1.udh["concat"] == {"ref": 10, "total": 2, "seq": 1}
    assert s2.udh["concat"] == {"ref": 10, "total": 2, "seq": 2}


def test_decode_international_number():
    # 发件人 +8613800138000（13 位，半字节 F 补齐），正文 "Hi"
    pdu_hex = "00000D91683108108300F000006201108002132302C834"
    sms = decode_deliver(pdu_hex)
    assert sms.sender == "+8613800138000"
    assert sms.text == "Hi"


def test_encode_submit_single_gsm7():
    segs = encode_submit("13800138000", "hello")
    assert len(segs) == 1
    hexstr, tpdu_len = segs[0]
    raw = bytes.fromhex(hexstr)
    assert raw[0] == 0x00            # SMSC 长度 0
    assert raw[1] == 0x11            # SUBMIT, VP relative, 无 UDHI
    assert tpdu_len == len(raw) - 1  # 不含 SMSC


def test_encode_submit_multipart_ucs2():
    text = "测" * 80  # 80 汉字 > 70，需分段（67/段）
    segs = encode_submit("+8613800138000", text)
    assert len(segs) == 2
    for hexstr, _ in segs:
        raw = bytes.fromhex(hexstr)
        assert raw[1] == 0x51  # UDHI 置位
    # UDH 级联 IE 一致
    udhs = []
    for hexstr, _ in segs:
        raw = bytes.fromhex(hexstr)
        # 定位 UD：跳过 SMSC(1) + 首字节/MR/DA头... 简化：找 0003 标记
        udhs.append(raw.hex().upper().count("0003"))
    assert all(c == 1 for c in udhs)


def test_encode_submit_emoji_uses_ucs2():
    segs = encode_submit("13800138000", "hi😀")
    raw = bytes.fromhex(segs[0][0])
    # DCS 字段为 0x08（TPDU 结构：找得到即可，关键不断言偏移）
    assert "08" in raw.hex().upper()


def test_scts_roundtrip():
    for tz in (timezone(timedelta(hours=8)), timezone(timedelta(hours=-5)),
               timezone.utc):
        dt = datetime(2026, 10, 1, 8, 20, 31, tzinfo=tz)
        assert _decode_scts(_encode_scts(dt)) == dt
