"""FakeSerial：脚本化串口桩，供 Modem reader 线程测试。

- write() 按命令前缀匹配脚本，把响应行排入接收队列（reader 线程异步读取）
- read() 阻塞+超时语义（配合 Modem._reader_loop）
- inject() 注入 URC 行
- AT+CMGS/AT+CMGW 自动回 `>` prompt；PDU（以 0x1A 结尾）回 pdu_response
"""
from __future__ import annotations

import queue
import threading


class FakeSerial:
    def __init__(self):
        self._rx: queue.Queue[bytes] = queue.Queue()
        self._leftover = b""
        self.writes: list[bytes] = []
        self._scripts: list[tuple[str, object, list]] = []
        self.pdu_response: list[str] = ["OK"]
        self.closed = False
        self._lock = threading.Lock()

    def script(self, prefix: str, lines) -> None:
        """注册脚本。lines 为行列表 / callable(cmd, n)->行列表 / None（永不响应）。"""
        self._scripts.append((prefix, lines, [0]))

    def _queue_lines(self, lines: list[str]) -> None:
        data = "".join("\r\n" + l for l in lines) + "\r\n"
        self._rx.put(data.encode())

    def inject(self, line: str) -> None:
        """注入一行 URC。"""
        self._rx.put((line + "\r\n").encode())

    def write(self, data: bytes) -> int:
        with self._lock:
            self.writes.append(data)
        if data.endswith(b"\x1a"):
            self._queue_lines(list(self.pdu_response))
            return len(data)
        text = data.decode(errors="replace").strip()
        if text.startswith("AT+CMGS=") or text.startswith("AT+CMGW="):
            self._rx.put(b"\r\n> ")  # prompt：无换行，由 reader 尾部捕获
            return len(data)
        for prefix, lines, counter in self._scripts:
            if text.startswith(prefix):
                counter[0] += 1
                resp = lines(text, counter[0]) if callable(lines) else lines
                if resp is None:
                    return len(data)  # 永不响应 -> 调用方超时
                self._queue_lines(list(resp))
                return len(data)
        self._queue_lines(["OK"])
        return len(data)

    def read(self, n: int = 1024) -> bytes:
        if self._leftover:
            chunk, self._leftover = self._leftover[:n], self._leftover[n:]
            return chunk
        try:
            data = self._rx.get(timeout=0.5)
        except queue.Empty:
            return b""
        chunk, self._leftover = data[:n], data[n:]
        return chunk

    def close(self) -> None:
        self.closed = True

    # ---- 断言辅助 ----
    def written_text(self) -> str:
        return b"".join(self.writes).decode(errors="replace")

    def count_writes_containing(self, sub: str) -> int:
        return sum(1 for w in self.writes if sub.encode() in w)
