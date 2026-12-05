"""短信服务：PDU 收发、长短信重组、验证码提取。

对应技术方案 §12：
- PDU 是基线；+CMTI -> +CMGR -> 解码 -> 分段重组 -> SQLite -> 事件
- 发送默认 dry-run（AT+CMGW 只写存储不发出），验收后才开 CMGS
- 验证码：正则候选 + 上下文加权 + 排除规则
"""
from __future__ import annotations

import hashlib
import re
import threading

from . import pdu
from .modem import Modem, AtError
from .protocol import new_id, now_iso, EVT_SMS_RECEIVED, EVT_SMS_SUBMITTED, EVT_SMS_FAILED

CMTI_RE = re.compile(r'\+CMTI:\s*"([^"]+)",(\d+)')
CMGR_RE = re.compile(r"\+CMGR:\s*(\d+)")

# 验证码候选：4~8 位数字，前后不能紧邻数字
OTP_RE = re.compile(r"(?<!\d)(\d{4,8})(?!\d)")
OTP_CONTEXT = re.compile(r"验证码|校验码|动态密码|one[\s-]?time|otp|verification code|auth code", re.I)
# 排除：金额、日期、疑似电话/长号
OTP_EXCLUDE_CTX = re.compile(r"[¥￥$€]|[0-9]+\s*元|尾号|order|订单|金额", re.I)


def extract_otp(text: str) -> tuple[str | None, float]:
    """返回 (验证码, 置信度 0~1)；无则 (None, 0.0)。"""
    cands = OTP_RE.findall(text)
    if not cands:
        return None, 0.0
    has_ctx = bool(OTP_CONTEXT.search(text))
    excluded = bool(OTP_EXCLUDE_CTX.search(text))
    # 选最像验证码的一个：有上下文时取第一个候选，否则取最短的
    code = cands[0] if has_ctx else min(cands, key=len)
    conf = 0.5
    if has_ctx:
        conf += 0.35
    if excluded:
        conf -= 0.4
    if len(code) == 6:
        conf += 0.05
    return code, round(max(0.0, min(1.0, conf)), 2)


class SmsService:
    def __init__(self, modem: Modem, store, bus, dry_run: bool = True):
        self.modem = modem
        self.store = store
        self.bus = bus
        self.dry_run = dry_run
        self._processed: set[tuple[str, int]] = set()  # (mem, index) 去重
        self._lock = threading.Lock()
        modem.on_urc("+CMTI:", self._on_cmti)

    # ---- 接收 ----
    def _on_cmti(self, line: str) -> None:
        m = CMTI_RE.search(line)
        if not m:
            return
        mem, index = m.group(1), int(m.group(2))
        key = (mem, index)
        with self._lock:
            if key in self._processed:
                return
            self._processed.add(key)
            if len(self._processed) > 5000:
                self._processed.clear()
        # 在后台线程读，避免阻塞 URC reader
        threading.Thread(target=self._read_and_store, args=(index,),
                         name=f"sms-read-{index}", daemon=True).start()

    def _read_and_store(self, index: int) -> None:
        try:
            lines = self.modem.execute(f"AT+CMGR={index}", timeout=8.0)
        except AtError:
            return
        pdu_hex = ""
        for ln in lines:
            if CMGR_RE.match(ln):
                continue
            if ln and all(c in "0123456789ABCDEFabcdef" for c in ln) and len(ln) >= 20:
                pdu_hex = ln
                break
        if not pdu_hex:
            return
        try:
            sms = pdu.decode_deliver(pdu_hex)
        except Exception:
            return
        pdu_hash = hashlib.sha256(pdu_hex.encode()).hexdigest()[:16]
        concat = sms.udh.get("concat")
        if concat:
            self._ingest_segment(sms, concat, pdu_hash)
        else:
            self._ingest_message(sms.sender, sms.text,
                                 sms.timestamp.isoformat() if sms.timestamp else now_iso(),
                                 pdu_hash)

    def _ingest_segment(self, sms, concat: dict, pdu_hash: str) -> None:
        ref, total, seq = concat["ref"], concat["total"], concat["seq"]
        is_new = self.store.save_segment(sms.sender, ref, total, seq, sms.text, now_iso())
        if not is_new:
            return  # 重复分段
        parts = self.store.get_segments(sms.sender, ref, total)
        if len(parts) < total:
            return  # 等其余分段（乱序可容忍）
        full = "".join(p["text"] for p in parts)
        self.store.clear_segments(sms.sender, ref, total)
        self._ingest_message(sms.sender, full,
                             sms.timestamp.isoformat() if sms.timestamp else now_iso(),
                             pdu_hash)

    def _ingest_message(self, sender: str, text: str, sent_at: str, pdu_hash: str) -> None:
        code, conf = extract_otp(text)
        msg_id = new_id()
        self.store.save_message(id=msg_id, direction="in", peer=sender, body=text,
                                status="received", otp_code=code or "",
                                otp_confidence=conf, pdu_hash=pdu_hash, sent_at=sent_at)
        self.bus.emit(EVT_SMS_RECEIVED, {
            "message_id": msg_id, "peer": sender, "body": text,
            "otp_code": code, "otp_confidence": conf, "sent_at": sent_at,
        })

    # ---- 发送 ----
    def send(self, to: str, body: str, client_message_id: str = "") -> dict:
        """发送短信。dry_run 时只 CMGW 写存储。返回提交结果。"""
        msg_id = new_id()
        self.store.save_message(id=msg_id, direction="out", peer=to, body=body,
                                status="sending", sent_at=now_iso())
        try:
            segments = pdu.encode_submit(to, body)
        except Exception as e:
            self._fail(msg_id, to, f"pdu_encode: {e}")
            raise
        refs: list[str] = []
        try:
            for pdu_hex, tpdu_len in segments:
                if self.dry_run:
                    lines = self.modem.send_pdu(f"AT+CMGW={tpdu_len}", pdu_hex)
                    m = re.search(r"\+CMGW:\s*(\d+)", " ".join(lines))
                    refs.append(f"STORED:{m.group(1)}" if m else "STORED:?")
                else:
                    lines = self.modem.send_pdu(f"AT+CMGS={tpdu_len}", pdu_hex)
                    m = re.search(r"\+CMGS:\s*(\d+)", " ".join(lines))
                    refs.append(m.group(1) if m else "?")
        except AtError as e:
            self._fail(msg_id, to, str(e))
            self.bus.emit(EVT_SMS_FAILED, {"message_id": msg_id, "to": to,
                                           "client_message_id": client_message_id,
                                           "error": str(e)})
            raise
        self.store.save_message(id=msg_id, direction="out", peer=to, body=body,
                                status="submitted" if not self.dry_run else "stored_dry_run",
                                sent_at=now_iso())
        self.bus.emit(EVT_SMS_SUBMITTED, {"message_id": msg_id, "to": to,
                                          "client_message_id": client_message_id,
                                          "refs": refs, "dry_run": self.dry_run})
        return {"message_id": msg_id, "refs": refs, "dry_run": self.dry_run}

    def _fail(self, msg_id: str, to: str, error: str) -> None:
        self.store.save_message(id=msg_id, direction="out", peer=to, body="",
                                status="failed", sent_at=now_iso())
