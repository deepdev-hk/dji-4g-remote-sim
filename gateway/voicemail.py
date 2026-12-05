"""答录机：网关在蜂窝侧接听，App 不必在线（对应技术方案 §13）。

状态机：
    WAITING -> ANSWERING -> GREETING -> RECORDING -> FINALIZING
        -> TRANSCRIBING -> READY
    任何阶段失败 -> ABORTED（挂断蜂窝腿并记录原因）

播放/录音/转写以 hook 注入，便于无硬件测试；
默认 hook 抛 NotImplementedError（Phase 2 才接真实音频/ASR）。

触发：来电后 N 秒无人接听（call.incoming 事件开始计时），
或 App 发命令转答录机。问候语须明确提示正在录音（合规要求）。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum

from .protocol import new_id, now_iso


class VMailState(str, Enum):
    WAITING = "WAITING"
    ANSWERING = "ANSWERING"
    GREETING = "GREETING"
    RECORDING = "RECORDING"
    FINALIZING = "FINALIZING"
    TRANSCRIBING = "TRANSCRIBING"
    READY = "READY"
    ABORTED = "ABORTED"


TERMINAL = {VMailState.READY, VMailState.ABORTED}


def _not_impl(what: str):
    raise NotImplementedError(f"Phase 2 未实现：{what}")


@dataclass
class VMailHooks:
    """音频/转写能力注入点。"""
    play_greeting: object = field(default=None)   # (call_id) -> None
    start_recording: object = field(default=None)  # (call_id) -> audio_path
    stop_recording: object = field(default=None)   # (audio_path) -> audio_path
    transcribe: object = field(default=None)       # (audio_path) -> str

    def __post_init__(self):
        if self.play_greeting is None:
            self.play_greeting = lambda call_id: _not_impl("播放问候语（需 PCM 下行）")
        if self.start_recording is None:
            self.start_recording = lambda call_id: _not_impl("开始录音（需 PCM 上行）")
        if self.stop_recording is None:
            self.stop_recording = lambda p: _not_impl("停止录音")
        if self.transcribe is None:
            self.transcribe = lambda p: _not_impl("语音转写（需 ASR）")


@dataclass
class VMailSession:
    id: str = field(default_factory=new_id)
    call_id: str = ""
    peer: str = ""
    state: VMailState = VMailState.WAITING
    audio_path: str = ""
    transcript: str = ""
    cause: str = ""
    created_at: str = field(default_factory=now_iso)


class VoicemailWorker:
    def __init__(self, calls, store, bus, hooks: VMailHooks | None = None,
                 answer_after_sec: int = 20, max_message_sec: int = 180):
        self.calls = calls
        self.store = store
        self.bus = bus
        self.hooks = hooks or VMailHooks()
        self.answer_after_sec = answer_after_sec
        self.max_message_sec = max_message_sec
        self._lock = threading.Lock()
        self._sessions: dict[str, VMailSession] = {}
        bus.subscribe(self._on_bus_event)

    # ---- 事件驱动 ----
    def _on_bus_event(self, evt: dict) -> None:
        if evt.get("name") == "call.incoming":
            self.arm(evt.get("session_id", ""), (evt.get("body") or {}).get("peer", ""))
        elif evt.get("name") in ("call.active", "call.ended"):
            # 用户自己接听/挂断了：取消对应的答录机计时
            self.disarm(evt.get("session_id", ""))

    def arm(self, call_id: str, peer: str = "") -> str:
        """来电后开始计时，无人接听则触发。返回 session id。"""
        session = VMailSession(call_id=call_id, peer=peer)
        with self._lock:
            self._sessions[session.id] = session
        t = threading.Timer(self.answer_after_sec, self.trigger, args=(session.id,))
        t.daemon = True
        t.start()
        return session.id

    def disarm(self, call_id: str) -> None:
        with self._lock:
            for sid, s in list(self._sessions.items()):
                if s.call_id == call_id and s.state == VMailState.WAITING:
                    s.state = VMailState.ABORTED
                    s.cause = "disarmed"

    def trigger(self, session_id: str) -> None:
        """计时到：网关在蜂窝侧接听并走完留言流程。"""
        with self._lock:
            s = self._sessions.get(session_id)
            if not s or s.state != VMailState.WAITING:
                return
            s.state = VMailState.ANSWERING
        try:
            self.calls.answer(s.call_id)  # ATA；失败则抛
            self._set(s, VMailState.GREETING)
            self.hooks.play_greeting(s.call_id)
            self._set(s, VMailState.RECORDING)
            s.audio_path = self.hooks.start_recording(s.call_id)
            # 录音时长上限由调用方用 stop_after 守护；此处简化为固定等待
            self._wait_recording(s)
            self._set(s, VMailState.FINALIZING)
            s.audio_path = self.hooks.stop_recording(s.audio_path)
            self._set(s, VMailState.TRANSCRIBING)
            s.transcript = self.hooks.transcribe(s.audio_path)
            self._set(s, VMailState.READY)
            self._save_voicemail(s)
            self.bus.emit("voicemail.ready", {
                "id": s.id, "call_id": s.call_id, "peer": s.peer,
                "transcript": s.transcript, "audio_path": s.audio_path,
            }, session_id=s.call_id)
        except Exception as e:
            self._abort(s, str(e))
        finally:
            try:
                self.calls.hangup(s.call_id)
            except Exception:
                pass

    def _wait_recording(self, s: VMailSession) -> None:
        """等对端挂断或达到时长上限。原型用轮询，生产用 VAD/静音检测。"""
        import time
        deadline = time.time() + self.max_message_sec
        while time.time() < deadline:
            call = self.calls.get_call(s.call_id)
            if not call or call.state.value in ("ENDED", "FAILED"):
                return  # 对端已挂断
            time.sleep(0.5)

    def _set(self, s: VMailSession, state: VMailState) -> None:
        with self._lock:
            s.state = state

    def _abort(self, s: VMailSession, cause: str) -> None:
        with self._lock:
            s.state = VMailState.ABORTED
            s.cause = cause
        self.bus.emit("voicemail.aborted", {"id": s.id, "call_id": s.call_id,
                                            "cause": cause}, session_id=s.call_id)

    def _save_voicemail(self, s: VMailSession) -> None:
        self.store.save_voicemail(id=s.id, call_id=s.call_id, audio_path=s.audio_path,
                                  transcript=s.transcript, created_at=now_iso())
