"""WebSocket JSON 信令服务（对应技术方案 §08）。

- 首消息必须是 auth（token 鉴权）；失败直接关闭
- 命令幂等：同一命令 id 命中 store.get_command 直接返回缓存，不再执行 AT
- 过期命令（expires_at 已过）拒绝执行
- 客户端可在 auth 时带 last_seq，补拉断线期间错过的事件
- EventBus 事件扇出给所有已鉴权客户端
- 阻塞的 AT 操作用 asyncio.to_thread，不卡事件循环

需要 websockets>=14（新 asyncio API）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

from websockets.asyncio.server import serve

from .protocol import (Envelope, now_iso, ack_envelope, error_envelope,
                       CMD_AUTH, CMD_CALL_DIAL, CMD_CALL_ANSWER, CMD_CALL_REJECT,
                       CMD_CALL_HANGUP, CMD_CALL_DTMF, CMD_SMS_SEND,
                       CMD_SMS_DELETE, CMD_SMS_MARK_READ, CMD_DEVICE_SNAPSHOT,
                       EVT_DEVICE_SNAPSHOT)

log = logging.getLogger("signaling")


class SignalingServer:
    def __init__(self, host: str, port: int, token: str, sms, calls, store, bus,
                 device_id: str = ""):
        self.host = host
        self.port = port
        self._token = token
        self.sms = sms
        self.calls = calls
        self.store = store
        self.bus = bus
        self.device_id = device_id
        self._clients: set = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bcast_q: asyncio.Queue | None = None
        self._server = None
        self._fanout_task: asyncio.Task | None = None

    # ---- 生命周期 ----
    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._bcast_q = asyncio.Queue()
        self.bus.subscribe(self._on_bus_event)
        self._fanout_task = asyncio.create_task(self._fanout())
        self._server = await serve(self._handle, self.host, self.port)
        log.info("signaling listening on %s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._fanout_task:
            self._fanout_task.cancel()
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        for ws in list(self._clients):
            try:
                await ws.close()
            except Exception:
                pass

    async def serve_forever(self) -> None:
        await self.start()
        try:
            await self._server.serve_forever()
        finally:
            await self.stop()

    # ---- 事件扇出（bus 回调跑在 modem 线程） ----
    def _on_bus_event(self, event_dict: dict) -> None:
        if self._loop and self._bcast_q:
            self._loop.call_soon_threadsafe(self._bcast_q.put_nowait, event_dict)

    async def _fanout(self) -> None:
        while True:
            evt = await self._bcast_q.get()
            data = json.dumps(evt, ensure_ascii=False)
            dead = []
            for ws in list(self._clients):
                try:
                    await ws.send(data)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self._clients.discard(ws)

    # ---- 连接处理 ----
    async def _handle(self, ws) -> None:
        authed = False
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
        except Exception:
            await ws.close()
            return
        try:
            msg = json.loads(raw)
        except Exception:
            await ws.close()
            return
        if not (isinstance(msg, dict) and msg.get("type") == "command"
                and msg.get("name") == CMD_AUTH):
            await ws.send(json.dumps(
                error_envelope(Envelope(), "auth_required",
                               "首消息必须是 auth 命令").to_dict(), ensure_ascii=False))
            await ws.close()
            return
        body = msg.get("body") or {}
        if body.get("token") != self._token:
            await ws.send(json.dumps(
                error_envelope(Envelope(), "auth_failed", "token 无效").to_dict(),
                ensure_ascii=False))
            await ws.close()
            return
        authed = True
        self._clients.add(ws)
        try:
            # 快照 + 断线补事件
            await ws.send(json.dumps(self._snapshot_event().to_dict(), ensure_ascii=False))
            last_seq = int(body.get("last_seq") or 0)
            for row in self.store.events_after(last_seq):
                env = Envelope(type=row["type"], name=row["name"],
                               session_id=row["session_id"], seq=row["seq"],
                               sent_at=row["created_at"], device_id=self.device_id,
                               body=json.loads(row["body"]))
                await ws.send(json.dumps(env.to_dict(), ensure_ascii=False))
            async for raw in ws:
                try:
                    await self._on_message(ws, json.loads(raw))
                except Exception as e:
                    log.warning("bad message: %s", e)
        finally:
            self._clients.discard(ws)

    def _snapshot_event(self) -> Envelope:
        active = self.calls.active_call()
        return Envelope(
            type="event", name=EVT_DEVICE_SNAPSHOT, device_id=self.device_id,
            body={
                "device_id": self.device_id,
                "modem": self._modem_info(),
                "active_call": self._call_dict(active) if active else None,
                "server_seq": self.store.last_seq(),
            })

    def _modem_info(self) -> dict:
        raw = self.store.kv_get("modem_info", "{}")
        try:
            return json.loads(raw)
        except Exception:
            return {}

    @staticmethod
    def _call_dict(call) -> dict:
        return {"call_id": call.id, "direction": call.direction,
                "peer": call.peer, "state": call.state.value,
                "started_at": call.started_at}

    # ---- 命令路由 ----
    async def _on_message(self, ws, msg: dict) -> None:
        cmd = Envelope.from_dict(msg)
        if cmd.type != "command":
            return
        # 过期命令拒绝
        if cmd.expires_at:
            try:
                exp = datetime.fromisoformat(cmd.expires_at)
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp < datetime.now(timezone.utc):
                    await self._send(ws, error_envelope(cmd, "expired", "命令已过期"))
                    return
            except ValueError:
                pass
        # 幂等：命中缓存直接返回
        cached = self.store.get_command(cmd.id)
        if cached is not None:
            await ws.send(json.dumps(cached, ensure_ascii=False))
            return
        try:
            result_body = await self._route(cmd)
            ack = ack_envelope(cmd, result_body, self.device_id).to_dict()
        except Exception as e:
            log.warning("command %s failed: %s", cmd.name, e)
            await self._send(ws, error_envelope(cmd, "handler_error", str(e)))
            return
        self.store.put_command(cmd.id, ack)
        await ws.send(json.dumps(ack, ensure_ascii=False))

    async def _send(self, ws, env: Envelope) -> None:
        await ws.send(json.dumps(env.to_dict(), ensure_ascii=False))

    async def _route(self, cmd: Envelope) -> dict:
        name, body = cmd.name, cmd.body or {}
        if name == CMD_CALL_DIAL:
            to = body.get("to", "")
            if not to:
                raise ValueError("缺少 to")
            call_id = await asyncio.to_thread(self.calls.dial, to,
                                              body.get("client_call_id", ""))
            return {"call_id": call_id}
        if name == CMD_CALL_ANSWER:
            await asyncio.to_thread(self.calls.answer, body["call_id"])
            return {"ok": True}
        if name == CMD_CALL_REJECT:
            await asyncio.to_thread(self.calls.reject, body["call_id"])
            return {"ok": True}
        if name == CMD_CALL_HANGUP:
            await asyncio.to_thread(self.calls.hangup, body["call_id"])
            return {"ok": True}
        if name == CMD_CALL_DTMF:
            await asyncio.to_thread(self.calls.dtmf, body["call_id"], body["digit"])
            return {"ok": True}
        if name == CMD_SMS_SEND:
            return await asyncio.to_thread(
                self.sms.send, body.get("to", ""), body.get("body", ""),
                body.get("client_message_id", ""))
        if name == CMD_SMS_MARK_READ:
            self.store.update_message_status(body["message_id"], "read")
            return {"ok": True}
        if name == CMD_SMS_DELETE:
            self.store.delete_message(body["message_id"])
            return {"ok": True}
        if name == CMD_DEVICE_SNAPSHOT:
            return self._snapshot_event().body
        raise ValueError(f"未知命令: {name}")
