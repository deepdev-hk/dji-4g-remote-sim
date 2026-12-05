"""网关主入口：组装所有服务并优雅退出。

    python -m gateway.main -c config.yaml

流程：读配置 -> Modem.open/initialize -> 各服务 -> WSS 信令；
SIGINT/SIGTERM 时先停信令、再关串口。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys

import yaml

from .bus import EventBus
from .calls import CallController
from .modem import Modem
from .signaling import SignalingServer
from .sms import SmsService
from .store import Store
from .voicemail import VoicemailWorker

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("main")


def load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def build(cfg: dict):
    store = Store(cfg.get("store", {}).get("path", "gateway.db"))
    dev = cfg.get("device", {})
    modem_cfg = cfg.get("modem", {})
    modem = Modem(port=dev.get("serial_port") or None,
                  baudrate=dev.get("baudrate", 115200),
                  usb_ids=tuple(modem_cfg.get("usb_ids", ("2ca3:4006", "2c7c:0125"))))
    modem.open()
    log.info("串口已打开，执行 AT 初始化…")
    info = modem.initialize()
    store.kv_put("modem_info", json.dumps(info, ensure_ascii=False))
    log.info("SIM 就绪，初始化完成")

    bus = EventBus(store, device_id=dev.get("device_id", "home-gateway-01"))
    sms = SmsService(modem, store, bus,
                     dry_run=cfg.get("sms", {}).get("dry_run", True))
    call_cfg = cfg.get("call", {})
    calls = CallController(modem, store, bus,
                           ring_merge_ms=call_cfg.get("ring_merge_ms", 500),
                           clcc_poll_interval=call_cfg.get("clcc_poll_interval", 1.0))
    vmail = None
    if cfg.get("voicemail", {}).get("enabled"):
        vcfg = cfg["voicemail"]
        vmail = VoicemailWorker(calls, store, bus,
                                answer_after_sec=vcfg.get("answer_after_sec", 20),
                                max_message_sec=vcfg.get("max_message_sec", 180))
        log.info("答录机已启用（音频/ASR hook 待 Phase 2 接入）")
    sig_cfg = cfg.get("signaling", {})
    server = SignalingServer(sig_cfg.get("host", "127.0.0.1"),
                             sig_cfg.get("port", 8765),
                             sig_cfg.get("token", "CHANGE-ME"),
                             sms, calls, store, bus,
                             device_id=dev.get("device_id", "home-gateway-01"))
    return modem, server


async def amain(cfg_path: str) -> None:
    cfg = load_config(cfg_path)
    modem, server = await asyncio.to_thread(build)
    loop = asyncio.get_running_loop()
    stop_evt = asyncio.Event()

    def _on_signal():
        log.info("收到退出信号，正在关闭…")
        stop_evt.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _on_signal)
        except NotImplementedError:
            pass  # Windows
    await server.start()
    log.info("网关运行中（Ctrl-C 退出）")
    await stop_evt.wait()
    await server.stop()
    await asyncio.to_thread(modem.close)
    log.info("已退出")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default="config.yaml")
    args = ap.parse_args()
    try:
        asyncio.run(amain(args.config))
    except KeyboardInterrupt:
        pass
    except Exception as e:
        log.error("启动失败: %s", e)
        sys.exit(1)


if __name__ == "__main__":
    main()
