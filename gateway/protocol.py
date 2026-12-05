"""WSS/JSON 信令协议（对应技术方案 §08）。

统一消息信封，所有命令/事件/ack/error 都长这样。
命令幂等：同一 id 24h 内重复发送直接返回缓存结果，不再执行 AT 指令。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone

PROTOCOL_VERSION = 1

# ---- 命令名 ----
CMD_AUTH = "auth"
CMD_CALL_DIAL = "call.dial"        # body: {to, client_call_id}
CMD_CALL_ANSWER = "call.answer"    # body: {call_id}
CMD_CALL_REJECT = "call.reject"    # body: {call_id}
CMD_CALL_HANGUP = "call.hangup"    # body: {call_id}
CMD_CALL_DTMF = "call.dtmf"        # body: {call_id, digit}
CMD_SMS_SEND = "sms.send"          # body: {to, body, client_message_id}
CMD_SMS_DELETE = "sms.delete"      # body: {message_id}
CMD_SMS_MARK_READ = "sms.mark_read"
CMD_DEVICE_SNAPSHOT = "device.snapshot"

# ---- 事件名 ----
EVT_CALL_INCOMING = "call.incoming"
EVT_CALL_ALERTING = "call.alerting"
EVT_CALL_ACTIVE = "call.active"
EVT_CALL_ENDED = "call.ended"
EVT_CALL_FAILED = "call.failed"
EVT_SMS_RECEIVED = "sms.received"
EVT_SMS_SUBMITTED = "sms.submitted"
EVT_SMS_FAILED = "sms.failed"
EVT_DEVICE_SNAPSHOT = "device.snapshot"
EVT_DEVICE_HEALTH = "device.health"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id() -> str:
    return uuid.uuid4().hex


@dataclass
class Envelope:
    v: int = PROTOCOL_VERSION
    type: str = "event"  # command | event | ack | error
    name: str = ""
    id: str = field(default_factory=new_id)
    device_id: str = ""
    session_id: str = ""  # 呼叫类消息填 call_id
    seq: int = 0
    sent_at: str = field(default_factory=now_iso)
    expires_at: str = ""
    body: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Envelope":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})


def ack_envelope(cmd: Envelope, body: dict, device_id: str = "") -> Envelope:
    return Envelope(type="ack", name=cmd.name, id=new_id(), device_id=device_id,
                    session_id=cmd.session_id, body=body)


def error_envelope(cmd: Envelope, code: str, message: str) -> Envelope:
    return Envelope(type="error", name=cmd.name, id=new_id(),
                    session_id=cmd.session_id,
                    body={"code": code, "message": message})
