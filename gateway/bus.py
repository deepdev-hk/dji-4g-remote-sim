"""线程安全的事件总线：网关内部服务 -> 信令层。

emit() 分配单调 seq 并持久化到 Store；订阅者收到完整 Envelope 字典。
"""
from __future__ import annotations

import threading
from typing import Callable

from .protocol import Envelope, now_iso


class EventBus:
    def __init__(self, store, device_id: str = ""):
        self._store = store
        self._device_id = device_id
        self._subs: list[Callable[[dict], None]] = []
        self._lock = threading.Lock()

    def subscribe(self, cb: Callable[[dict], None]) -> None:
        with self._lock:
            self._subs.append(cb)

    def emit(self, name: str, body: dict, session_id: str = "",
             type_: str = "event") -> dict:
        env = Envelope(type=type_, name=name, device_id=self._device_id,
                       session_id=session_id, sent_at=now_iso(), body=body)
        seq = self._store.append_event(type_, name, session_id, body, env.sent_at)
        env.seq = seq
        d = env.to_dict()
        with self._lock:
            subs = list(self._subs)
        for cb in subs:
            try:
                cb(d)
            except Exception:
                pass
        return d
