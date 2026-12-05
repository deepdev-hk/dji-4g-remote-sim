"""3GPP TS 23.040 PDU 编解码。

- SMS-DELIVER 解码（+CMGR/+CMGL 上报）
- SMS-SUBMIT 编码（AT+CMGS/CMGW 用），自动分段（UDHI 级联）
- 字母表：GSM 7-bit（含扩展表）、UCS-2；中文走 UCS-2
- semi-octet 地址编码、SCTS 时间戳

只依赖标准库，可独立测试。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
import random

# ---- GSM 7-bit 默认字母表（按 septet 值索引，共 128 项） ----
GSM7_BASIC = (
    "@£$¥èéùìòÇ\nØø\rÅå"
    "Δ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ"
    " !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§"
    "¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
assert len(GSM7_BASIC) == 128

# 扩展表：ESC(0x1B) 后的 septet -> 字符
GSM7_EXT = {
    0x0A: "\x0c", 0x14: "^", 0x28: "{", 0x29: "}",
    0x2F: "\\", 0x3C: "[", 0x3D: "~", 0x3E: "]",
    0x40: "|", 0x65: "€",
}
_GSM7_REV = {c: i for i, c in enumerate(GSM7_BASIC) if c != "\x1b"}
_GSM7_EXT_REV = {c: i for i, c in GSM7_EXT.items()}

DCS_GSM7 = 0x00
DCS_UCS2 = 0x08


def gsm7_encode(text: str) -> list[int]:
    """文本 -> septet 列表；含扩展表字符占 2 个 septet。"""
    out: list[int] = []
    for ch in text:
        if ch in _GSM7_REV:
            out.append(_GSM7_REV[ch])
        elif ch in _GSM7_EXT_REV:
            out.extend([0x1B, _GSM7_EXT_REV[ch]])
        else:
            raise ValueError(f"字符 {ch!r} 不在 GSM 7-bit 字母表内")
    return out


def gsm7_decode(septets: list[int]) -> str:
    out: list[str] = []
    it = iter(septets)
    for s in it:
        if s == 0x1B:
            s2 = next(it, 0x00)
            out.append(GSM7_EXT.get(s2, " "))
        else:
            out.append(GSM7_BASIC[s])
    return "".join(out)


def _pack_septets(septets: list[int], udh: bytes) -> bytes:
    """septet 流 -> octet（含 UDH 时自动加 fill bit）。返回完整 UD（含 UDHL）。"""
    bits: list[int] = []
    if udh:
        header_octets = 1 + len(udh)
        fill = (7 - (header_octets * 8 % 7)) % 7
        bits.extend([0] * fill)
    for s in septets:
        bits.extend((s >> i) & 1 for i in range(7))
    while len(bits) % 8:
        bits.append(0)
    packed = bytearray()
    for i in range(0, len(bits), 8):
        byte = 0
        for j in range(8):
            byte |= bits[i + j] << j
        packed.append(byte)
    if udh:
        return bytes([len(udh)]) + udh + bytes(packed)
    return bytes(packed)


def _unpack_septets(packed: bytes, header_octets: int, count: int) -> list[int]:
    bits: list[int] = []
    for b in packed:
        bits.extend((b >> i) & 1 for i in range(8))
    fill = (7 - (header_octets * 8 % 7)) % 7 if header_octets else 0
    pos = header_octets * 8 + fill
    septets: list[int] = []
    for _ in range(count):
        s = 0
        for i in range(7):
            if pos + i < len(bits):
                s |= bits[pos + i] << i
        septets.append(s)
        pos += 7
    return septets


def _encode_address(number: str) -> tuple[bytes, int]:
    digits = number.lstrip("+")
    ton_npi = 0x91 if number.startswith("+") else 0x81
    out = bytearray()
    for i in range(0, len(digits), 2):
        lo = int(digits[i])
        hi = int(digits[i + 1]) if i + 1 < len(digits) else 0xF
        out.append((hi << 4) | lo)
    return bytes([ton_npi]) + bytes(out), len(digits)


def _decode_address(data: bytes, digit_len: int) -> str:
    ton_npi = data[0] if data else 0x81
    digits: list[str] = []
    for b in data[1:]:
        digits.append(str(b & 0x0F))
        digits.append(str((b >> 4) & 0x0F))
    number = "".join(digits)[:digit_len]
    if ton_npi == 0x91:
        number = "+" + number
    return number


def _decode_scts(octets: bytes) -> datetime:
    v = [((b & 0x0F) * 10 + ((b >> 4) & 0x0F)) for b in octets]
    tz_byte = octets[6]
    sign = -1 if (tz_byte & 0x08) else 1
    # 时区以 15 分钟为单位；低半字节 bit3 为符号位
    tz_val = ((tz_byte & 0x07) * 10 + ((tz_byte >> 4) & 0x0F))
    tz = timezone(sign * timedelta(minutes=tz_val * 15))
    return datetime(2000 + v[0], v[1], v[2], v[3], v[4], v[5], tzinfo=tz)


def _encode_scts(dt: datetime) -> bytes:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    off_min = int(dt.utcoffset().total_seconds() // 60)
    sign = off_min < 0
    quarters = abs(off_min) // 15
    tens, ones = quarters // 10, quarters % 10
    if sign:
        tens |= 0x08
    out = bytearray()
    for f in [dt.year % 100, dt.month, dt.day, dt.hour, dt.minute, dt.second]:
        out.append(((f % 10) << 4) | (f // 10))
    out.append((ones << 4) | tens)  # 半字节交换：低半字节为十位
    return bytes(out)


def _parse_udh(udh: bytes) -> dict:
    """解析 UDH 信息元，返回级联信息等。"""
    ies: dict = {}
    i = 0
    while i + 2 <= len(udh):
        iei, iedl = udh[i], udh[i + 1]
        ied = udh[i + 2:i + 2 + iedl]
        if iei == 0x00 and iedl == 3:      # 8-bit 级联
            ies["concat"] = {"ref": ied[0], "total": ied[1], "seq": ied[2]}
        elif iei == 0x08 and iedl == 4:    # 16-bit 级联
            ies["concat"] = {"ref": (ied[0] << 8) | ied[1], "total": ied[2], "seq": ied[3]}
        i += 2 + iedl
    return ies


@dataclass
class DecodedSms:
    sender: str = ""
    text: str = ""
    timestamp: datetime | None = None
    pid: int = 0
    dcs: int = 0
    udh: dict = field(default_factory=dict)
    smsc: str = ""


def decode_deliver(pdu_hex: str) -> DecodedSms:
    """解码 SMS-DELIVER PDU（+CMGR/+CMGL 返回的 PDU 部分）。"""
    data = bytes.fromhex(pdu_hex)
    i = 0
    smsc_len = data[0]
    i += 1
    smsc = ""
    if smsc_len:
        smsc = _decode_address(data[i:i + smsc_len], (smsc_len - 1) * 2)
    i += smsc_len
    pdu_type = data[i]
    i += 1
    udhi = bool(pdu_type & 0x40)
    oa_len = data[i]
    i += 1
    oa_octets = 1 + (oa_len + 1) // 2
    sender = _decode_address(data[i:i + oa_octets], oa_len)
    i += oa_octets
    pid = data[i]
    i += 1
    dcs = data[i]
    i += 1
    ts = _decode_scts(data[i:i + 7])
    i += 7
    udl = data[i]
    i += 1
    ud = data[i:]

    udh_info: dict = {}
    text = ""
    header_octets = 0
    if udhi:
        udhl = ud[0]
        udh_info = _parse_udh(ud[1:1 + udhl])
        header_octets = 1 + udhl

    if dcs == DCS_UCS2:
        body = ud[header_octets:]
        text = body.decode("utf-16-be", errors="replace")
    elif dcs & 0x0C == 0x00:  # GSM 7-bit 系
        septets = _unpack_septets(ud, header_octets, udl)
        text = gsm7_decode(septets)
    else:  # 8-bit data：尽力而为
        text = ud[header_octets:].decode("latin-1")

    return DecodedSms(sender=sender, text=text, timestamp=ts, pid=pid,
                      dcs=dcs, udh=udh_info, smsc=smsc)


def _choose_alphabet(text: str) -> int:
    try:
        gsm7_encode(text)
        return DCS_GSM7
    except ValueError:
        return DCS_UCS2


def encode_submit(dest: str, text: str) -> list[tuple[str, int]]:
    """编码 SMS-SUBMIT PDU。返回 [(pdu_hex, tpdu_len)]，长短信自动分段。

    tpdu_len 为 AT+CMGS 所需长度（不含 SMSC 的 TPDU octet 数）。
    """
    dcs = _choose_alphabet(text)
    if dcs == DCS_GSM7:
        septets = gsm7_encode(text)
        single, multi = 160, 153
        units = septets
    else:
        raw = text.encode("utf-16-be")
        single, multi = 140, 134  # octet 上限
        units = raw

    if len(units) <= single:
        segments = [units]
    else:
        segments = [units[i:i + multi] for i in range(0, len(units), multi)]
    ref = random.randrange(0, 256)
    total = len(segments)

    da, da_len = _encode_address(dest)
    result: list[tuple[str, int]] = []
    for idx, seg in enumerate(segments, start=1):
        if total > 1:
            udh = bytes([0x00, 0x03, ref, total, idx])
            first = 0x51  # UDHI
        else:
            udh = b""
            first = 0x11  # VP relative
        if dcs == DCS_GSM7:
            ud = _pack_septets(seg, udh)
            udl = len(seg)
        else:
            ud = (bytes([len(udh)]) + udh if udh else b"") + seg
            udl = len(ud)
        tpdu = (bytes([first, 0x00, da_len]) + da
                + bytes([0x00, dcs, 0xA7, udl]) + ud)  # VP=0xA7 约 24h
        full = b"\x00" + tpdu  # SMSC 长度 0 = 用模块默认
        result.append((full.hex().upper(), len(tpdu)))
    return result
