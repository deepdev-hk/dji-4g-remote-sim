"""呼叫控制：有限状态机拥有蜂窝呼叫（对应技术方案 §07）。

状态：
    IDLE -> DIALING -> ALERTING -> ACTIVE -> HANGING_UP -> ENDED -> IDLE
    IDLE -> INCOMING -> ANSWERING -> ACTIVE
    任意 -> FAILED

- RING/+CLIP 用 500ms 合并窗口生成 call.incoming（来电号码取窗口内最后一个 +CLIP）
- DIALING/ALERTING/ANSWERING 期间轮询 AT+CLCC，按 stat 推进状态
  （0=active, 2=dialing, 3=alerting, 4=incoming）
- NO CARRIER -> ENDED，落 CDR；所有操作按 call_id 幂等（重复 hangup 直接返回）
- 同一时刻只允许一路呼叫（原型约束，对应“单控制租约”）
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum

from .modem import Modem, AtError
from .protocol import (new_id, now_iso, EVT_CALL_INCOMING, EVT_CALL_ALERTING,
                       EVT_CALL_ACTIVE, EVT_CALL_ENDED, EVT_CALL_FAILED)

CLCC_RE = re.compile(r'\+CLCC:\s*(\d+),(\d+),(\d+),(\d+),(\d+)(?:,"([^"]*)",(\d+))?')
CLIP_RE = re.compile(r'\+CLIP:\s*"([^"]*)"')

# CLCC stat 含义
STAT_ACTIVE, STAT_HELD, STAT_DIALING, STAT_ALERTING, STAT_INCOMING = 0, 1, 2, 3, 4

TERMINAL = {"ENDED", "FAILED"}


class CallState(str, Enum):
    IDLE = "IDLE"
    DIALING = "DIALING"
    ALERTING = "ALERTING"
    INCOMING = "INCOMING"
    ANSWERING = "ANSWERING"
    ACTIVE = "ACTIVE"
    HANGING_UP = "HANGING_UP"
    ENDED = "ENDED"
    FAILED = "FAILED"


@dataclass
class Call:
    id: str = field(default_factory=new_id)
    direction: str = "out"  # out | in
    peer: str = ""
    state: CallState = CallState.IDLE
    started_at: str = field(default_factory=now_iso)
    ended_at: str = ""
    cause: str = ""
    _notified: set = field(default_factory=set, repr=False)
    _seen_clcc: bool = field(default=False, repr=False)


class CallController:
    def __init__(self, modem: Modem, store, bus, ring_merge_ms: int = 500,
                 clcc_poll_interval: float = 1.0):
        self.modem = modem
        self.store = store
        self.bus = bus
        self._ring_merge_s = ring_merge_ms / 1000.0
        self._poll_interval = clcc_poll_interval
        self._lock = threading.Lock()
        self._call: Call | None = None
        self._ring_timer: threading.Timer | None = None
        self._clip_numbers: list[str] = []
        modem.on_urc("RING", self._on_ring)
        modem.on_urc("+CLIP:", self._on_clip)
        modem.on_urc("NO CARRIER", self._on_no_carrier)

    # ---- 对外 API ----
    def active_call(self) -> Call | None:
        with self._lock:
            c = self._call
            return c if c and c.state.value not in TERMINAL else None

    def get_call(self, call_id: str) -> Call | None:
        with self._lock:
            return self._call if self._call and self._call.id == call_id else None

    def dial(self, to: str, client_call_id: str = "") -> str:
        """拨号。返回 call_id。已有通话时抛 AtError。"""
        with self._lock:
            if self._call and self._call.state.value not in TERMINAL:
                raise AtError("已有通话进行中，拒绝新的拨号")
            call = Call(direction="out", peer=to, state=CallState.DIALING)
            self._call = call
        self._persist(call)
        self._event(call, "call.dialing", {"to": to, "client_call_id": client_call_id})
        try:
            self.modem.execute(f"ATD{to};", timeout=10.0)
        except AtError as e:
            self._fail(call, f"atd_error: {e}")
            raise
        self._start_poller(call)
        return call.id

    def answer(self, call_id: str) -> None:
        call = self._require(call_id, (CallState.INCOMING,))
        self._set_state(call, CallState.ANSWERING)
        try:
            self.modem.execute("ATA", timeout=10.0)
        except AtError as e:
            self._fail(call, f"ata_error: {e}")
            raise
        self._start_poller(call)

    def hangup(self, call_id: str) -> None:
        """幂等：未知或已结束的呼叫直接返回，不抛错（客户端可安全重试）。"""
        with self._lock:
            call = self._call if self._call and self._call.id == call_id else None
        if not call or call.state.value in TERMINAL:
            return
        self._set_state(call, CallState.HANGING_UP)
        try:
            self.modem.execute("ATH", timeout=5.0)
        except AtError:
            pass  # 对端可能已挂断，靠 NO CARRIER / CLCC 收敛
        # 兜底：3 秒后若仍未 ENDED，强制收敛（NO CARRIER 可能丢 URC）
        t = threading.Timer(3.0, self._hangup_guard, args=(call.id,))
        t.daemon = True
        t.start()

    def reject(self, call_id: str) -> None:
        call = self._require(call_id, (CallState.INCOMING,))
        call.cause = "rejected_local"
        self.hangup(call_id)

    def dtmf(self, call_id: str, digit: str) -> None:
        call = self._require(call_id, (CallState.ACTIVE,))
        if not re.fullmatch(r"[0-9A-D#*]", digit):
            raise AtError(f"非法 DTMF: {digit}")
        self.modem.execute(f'AT+VTS="{digit}"', timeout=5.0)

    # ---- URC ----
    def _on_ring(self, line: str) -> None:
        with self._lock:
            if self._ring_timer:
                self._ring_timer.cancel()
            self._ring_timer = threading.Timer(self._ring_merge_s, self._fire_incoming)
            self._ring_timer.daemon = True
            self._ring_timer.start()

    def _on_clip(self, line: str) -> None:
        m = CLIP_RE.search(line)
        if m:
            with self._lock:
                self._clip_numbers.append(m.group(1))

    def _fire_incoming(self) -> None:
        with self._lock:
            self._ring_timer = None
            peer = self._clip_numbers[-1] if self._clip_numbers else ""
            self._clip_numbers.clear()
            if self._call and self._call.state.value not in TERMINAL:
                return  # 通话中来电：原型暂不支持呼叫等待，直接忽略
            call = Call(direction="in", peer=peer, state=CallState.INCOMING)
            self._call = call
        self._persist(call)
        self._emit(call, EVT_CALL_INCOMING, {"peer": peer, "direction": "in"})

    def _on_no_carrier(self, line: str) -> None:
        with self._lock:
            call = self._call
            if not call or call.state.value in TERMINAL:
                return
            cause = call.cause or "no_carrier"
        self._finish(call, cause)

    # ---- CLCC 轮询 ----
    def _start_poller(self, call: Call) -> None:
        t = threading.Thread(target=self._poll_loop, args=(call,),
                             name=f"clcc-{call.id[:8]}", daemon=True)
        t.start()

    def _poll_loop(self, call: Call) -> None:
        while True:
            with self._lock:
                st = call.state
                mine = self._call is call
            if not mine or st.value in TERMINAL:
                return
            if st not in (CallState.DIALING, CallState.ALERTING,
                          CallState.ANSWERING, CallState.ACTIVE):
                return
            try:
                lines = self.modem.execute("AT+CLCC", timeout=5.0)
            except AtError:
                time.sleep(self._poll_interval)
                continue
            entries = [m.groups() for l in lines if (m := CLCC_RE.match(l))]
            self._apply_clcc(call, entries)
            time.sleep(self._poll_interval)

    def _apply_clcc(self, call: Call, entries: list) -> None:
        # 取与本呼叫方向一致的条目（out->dir 0，in->dir 1）
        want_dir = "0" if call.direction == "out" else "1"
        mine = [e for e in entries if e[1] == want_dir] or entries[:1]
        if not mine:
            if call._seen_clcc and call.state == CallState.ACTIVE:
                self._finish(call, "clcc_gone")  # 通话中条目消失：对端挂断但 URC 丢失
            elif call._seen_clcc and call.state in (CallState.DIALING, CallState.ALERTING):
                self._fail(call, "clcc_gone")
            return
        call._seen_clcc = True
        stat = int(mine[0][2])
        number = mine[0][5] or call.peer
        if number and not call.peer:
            call.peer = number
        if stat == STAT_ACTIVE and call.state != CallState.ACTIVE:
            self._set_state(call, CallState.ACTIVE)
            self._emit_once(call, "active", EVT_CALL_ACTIVE,
                            {"peer": call.peer, "direction": call.direction})
        elif stat == STAT_ALERTING and call.state == CallState.DIALING:
            self._set_state(call, CallState.ALERTING)
            self._emit_once(call, "alerting", EVT_CALL_ALERTING,
                            {"peer": call.peer, "direction": call.direction})
        elif stat == STAT_DIALING and call.state not in (CallState.DIALING,):
            self._set_state(call, CallState.DIALING)

    def _hangup_guard(self, call_id: str) -> None:
        with self._lock:
            call = self._call
            if not call or call.id != call_id:
                return
            if call.state != CallState.HANGING_UP:
                return
        # ATH 已发但 3s 内无 NO CARRIER：强制收敛，避免 HANGING_UP 卡死
        self._finish(call, call.cause or "hangup_timeout")

    # ---- 内部 ----
    def _require(self, call_id: str, states: tuple | None) -> Call:
        with self._lock:
            call = self._call if self._call and self._call.id == call_id else None
        if not call:
            raise AtError(f"未知 call_id: {call_id}")
        if states is not None and call.state not in states:
            raise AtError(f"呼叫状态 {call.state.value} 不允许此操作")
        return call

    def _set_state(self, call: Call, state: CallState) -> None:
        with self._lock:
            call.state = state
        self._persist(call)

    def _persist(self, call: Call) -> None:
        self.store.save_call(id=call.id, direction=call.direction, peer=call.peer,
                             state=call.state.value, started_at=call.started_at,
                             ended_at=call.ended_at, cause=call.cause)

    def _event(self, call: Call, type_: str, payload: dict) -> None:
        self.store.append_call_event(call.id, type_, payload, now_iso())

    def _emit(self, call: Call, name: str, body: dict) -> dict:
        self._event(call, name, body)
        return self.bus.emit(name, body, session_id=call.id)

    def _emit_once(self, call: Call, key: str, name: str, body: dict) -> None:
        with self._lock:
            if key in call._notified:
                return
            call._notified.add(key)
        self._emit(call, name, body)

    def _finish(self, call: Call, cause: str) -> None:
        with self._lock:
            if call.state.value in TERMINAL:
                return
            call.state = CallState.ENDED
            call.cause = cause
            call.ended_at = now_iso()
            if self._call is call:
                self._call = None
        self._persist(call)
        body = {"peer": call.peer, "direction": call.direction, "cause": cause,
                "started_at": call.started_at, "ended_at": call.ended_at}
        self._emit(call, EVT_CALL_ENDED, body)  # 落 CDR：calls 表即详单

    def _fail(self, call: Call, cause: str) -> None:
        with self._lock:
            if call.state.value in TERMINAL:
                return
            call.state = CallState.FAILED
            call.cause = cause
            call.ended_at = now_iso()
            if self._call is call:
                self._call = None
        self._persist(call)
        self._emit(call, EVT_CALL_FAILED,
                   {"peer": call.peer, "direction": call.direction, "cause": cause})
