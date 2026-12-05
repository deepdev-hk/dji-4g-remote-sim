"""AT 会话层：串口发现、命令串行化、URC 分流。

设计要点（对应技术方案 §07）：
- 串口只有一个 reader 线程，按 CR/LF 和 `>` prompt 分帧
- 当前命令只消费其预期响应与最终码；RING/+CLIP/+CMTI/NO CARRIER
  无条件进入 URC 总线
- 每个命令 2~15s 截止；USB 重枚举后按稳定路径重新发现
- transport 可注入 FakeSerial，便于无硬件测试
"""
from __future__ import annotations

import re
import threading
import time
from typing import Callable

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # pragma: no cover
    serial = None

DEFAULT_BAUDRATE = 115200
KNOWN_USB_IDS = ("2ca3:4006", "2c7c:0125")  # QDC507 系

# URC 前缀：无条件进 URC 总线
URC_PREFIXES = (
    "RING", "+CLIP:", "+CMTI:", "+CDS:", "+CDSI:",
    "NO CARRIER", "BUSY", "NO ANSWER", "NO DIALTONE",
    "+CIEV:", "+CDEV:",
)
# 命令最终结果码
FINAL_RE = re.compile(r"^(OK|ERROR|\+CMS ERROR.*|\+CME ERROR.*|NO CARRIER|BUSY|NO ANSWER|NO DIALTONE)$")


class AtError(Exception):
    pass


class AtTimeout(AtError):
    pass


class AtCmsError(AtError):
    def __init__(self, code: str):
        super().__init__(f"+CMS ERROR: {code}")
        self.code = code


def discover_port(usb_ids=KNOWN_USB_IDS) -> str:
    """按 USB VID:PID 自动发现 AT 串口；找不到则抛错。"""
    if serial is None:
        raise AtError("未安装 pyserial")
    # 优先稳定 by-id 路径
    import glob
    for path in sorted(glob.glob("/dev/serial/by-id/*")):
        return path
    for p in serial.tools.list_ports.comports():
        hwid = (p.hwid or "").lower()
        if any(uid in hwid for uid in usb_ids):
            return p.device
    raise AtError(f"未发现匹配 {usb_ids} 的串口")


class Modem:
    def __init__(self, port: str | None = None, baudrate: int = DEFAULT_BAUDRATE,
                 transport=None, usb_ids=KNOWN_USB_IDS):
        self._port_name = port or discover_port(usb_ids)
        self._baudrate = baudrate
        self._serial = transport  # 注入 FakeSerial
        self._lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None
        self._running = False
        # 当前命令上下文（仅 reader 线程与 execute 协作修改）
        self._cmd_event = threading.Event()
        self._cmd_lines: list[str] = []
        self._cmd_text: str | None = None
        self._prompt_event = threading.Event()
        self._urc_handlers: list[tuple[str, Callable[[str], None]]] = []

    # ---- URC ----
    def on_urc(self, prefix: str, handler: Callable[[str], None]) -> None:
        self._urc_handlers.append((prefix, handler))

    def _emit_urc(self, line: str) -> None:
        for prefix, handler in self._urc_handlers:
            if line.startswith(prefix):
                try:
                    handler(line)
                except Exception:
                    pass  # URC 处理永不阻塞 reader

    # ---- 生命周期 ----
    def open(self) -> None:
        if self._serial is None:
            if serial is None:
                raise AtError("未安装 pyserial")
            self._serial = serial.Serial(self._port_name, self._baudrate, timeout=0.5)
        self._running = True
        self._reader_thread = threading.Thread(target=self._reader_loop,
                                               name="modem-reader", daemon=True)
        self._reader_thread.start()

    def close(self) -> None:
        self._running = False
        if self._reader_thread:
            self._reader_thread.join(timeout=2)
        try:
            if self._serial:
                self._serial.close()
        except Exception:
            pass

    # ---- reader ----
    def _reader_loop(self) -> None:
        buf = b""
        while self._running:
            try:
                chunk = self._serial.read(1024)
            except Exception:
                time.sleep(0.2)
                continue
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("utf-8", errors="replace").strip("\r").strip()
                if not line:
                    continue
                self._dispatch(line)
            # `>` prompt 通常不带换行（"\r\n> "），在此捕获
            tail = buf.strip()
            if tail in (b">", b"> "):
                buf = b""
                self._prompt_event.set()

    def _dispatch(self, line: str) -> None:
        if line == ">":
            self._prompt_event.set()
            return
        is_urc = line.startswith(URC_PREFIXES)
        if is_urc:
            self._emit_urc(line)  # URC 无条件进总线
            # 拨号等命令的最终码也可能是 URC 形式（如 NO CARRIER）
            if self._cmd_text is not None and FINAL_RE.match(line):
                self._cmd_lines.append(line)
                self._cmd_text = None
                self._cmd_event.set()
            return
        if self._cmd_text is not None:
            if line == self._cmd_text:
                return  # 回显（ATE0 之前）
            self._cmd_lines.append(line)
            if FINAL_RE.match(line):
                self._cmd_text = None
                self._cmd_event.set()
            return
        # 无命令在飞时的杂散行：忽略（可接日志）

    # ---- 命令 ----
    def execute(self, cmd: str, timeout: float = 5.0) -> list[str]:
        """发送 AT 命令，返回响应行（含最终码）。超时抛 AtTimeout。"""
        with self._lock:
            self._cmd_lines = []
            self._cmd_text = cmd
            self._cmd_event.clear()
            self._serial.write((cmd + "\r").encode())
            if not self._cmd_event.wait(timeout):
                self._cmd_text = None
                raise AtTimeout(f"{cmd} 超时 {timeout}s")
            lines = self._cmd_lines
        final = lines[-1] if lines else ""
        if final.startswith("+CMS ERROR"):
            raise AtCmsError(final.split(":", 1)[1].strip())
        if final == "ERROR":
            raise AtError(f"{cmd} -> ERROR")
        return lines

    def send_pdu(self, cmd: str, pdu_hex: str, timeout: float = 15.0) -> list[str]:
        """CMGS/CMGW 两阶段发送：等 `>` prompt 后发 PDU + Ctrl-Z。

        prompt 由 reader 线程捕获（避免与 reader 争抢串口读取）。
        """
        with self._lock:
            self._prompt_event.clear()
            self._serial.write((cmd + "\r").encode())
            if not self._prompt_event.wait(timeout):
                raise AtTimeout(f"{cmd} 未收到 '>' prompt")
            self._cmd_lines = []
            self._cmd_text = "__pdu__"
            self._cmd_event.clear()
            self._serial.write(pdu_hex.encode() + b"\x1a")
            if not self._cmd_event.wait(timeout):
                self._cmd_text = None
                raise AtTimeout(f"{cmd} PDU 发送超时")
            lines = self._cmd_lines
        final = lines[-1] if lines else ""
        if final.startswith("+CMS ERROR"):
            raise AtCmsError(final.split(":", 1)[1].strip())
        # 成功：信息响应 +CMGS:/+CMGW: 之后跟最终码 OK
        joined = " ".join(lines)
        if final == "OK" and ("+CMGS:" in joined or "+CMGW:" in joined):
            return lines
        raise AtError(f"{cmd} 发送失败: {final or lines}")

    # ---- 初始化序列（对应技术方案 §06） ----
    INIT_SEQUENCE = [
        ("AT", 3.0),
        ("ATE0", 3.0),
        ("AT+CMEE=2", 3.0),
        ("AT+CPIN?", 5.0),
        ("AT+CLIP=1", 3.0),
        ("AT+CMGF=0", 3.0),          # PDU 模式
        ("AT+CNMI=2,1,0,1,0", 3.0),  # 新短信走 +CMTI 上报
    ]

    def initialize(self) -> dict:
        info: dict = {}
        for cmd, tmo in self.INIT_SEQUENCE:
            lines = self.execute(cmd, timeout=tmo)
            info[cmd] = lines
        cpin = " ".join(info.get("AT+CPIN?", []))
        if "READY" not in cpin:
            raise AtError(f"SIM 未就绪: {cpin}")
        return info
