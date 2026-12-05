# DJI 4G Remote SIM Gateway

Turn a DJI 4G cellular module plugged into a home host (e.g. a Raspberry Pi)
into a **remote SIM gateway**: your SIM stays at home, and an iPhone app
(CellBridge, in `ios/`) makes and receives calls and SMS through it over a
WebSocket signaling channel.

> **Status: working prototype, hardware acceptance pending.**
> The gateway's full test suite (45 tests) passes against a fake serial
> modem — no hardware needed to run it. The read-only acceptance script for
> real hardware (`tools/acceptance.py`) is written but has not yet been run
> against a physical module. The WebRTC audio bridge is an interface stub
> (Phase 2), and the iOS app has not yet been compiled on a device. Details
> in [Project status](#project-status).

## 中文简介

把插在家中树莓派上的 DJI 4G 模块变成一台「远程 SIM 网关」：SIM 卡留在家里，
iPhone App（`ios/` 下的 CellBridge）通过 WebSocket 信令远程接打电话、收发短信。
网关的 45 个测试已全部在 FakeSerial（模拟串口）上通过；真机验收脚本已备好、
尚未上真模块验证；WebRTC 音频桥目前是 Phase 2 接口骨架。

## How it works

```
┌──────────────┐   AT commands    ┌────────────────────┐  WebSocket/JSON  ┌──────────────┐
│ DJI 4G module│ ◄── serial ────► │  Gateway (Python)  │ ◄──────────────► │  CellBridge  │
│  (QDC507)    │   URC events     │  modem · SMS ·     │  commands/events │  iOS app     │
│  + your SIM  │                  │  calls · store     │                  │  PushKit +   │
└──────────────┘                  └────────────────────┘                  │  CallKit     │
        ▲                                  ▲                              └──────────────┘
        │ cellular                         │ PCM ⇄ WebRTC audio (Phase 2)
   carrier network                         └──────── media bridge (stub)
```

- **Modem layer** (`gateway/modem.py`) — a single reader thread owns the AT
  serial port. Commands are serialized with per-command deadlines;
  unsolicited result codes (`RING`, `+CLIP`, `+CMTI`, `NO CARRIER`, …) are
  fanned out to an event bus instead of being swallowed by whichever command
  happens to be in flight. The port is auto-discovered by USB VID:PID
  (`2ca3:4006`, `2c7c:0125`) with `/dev/serial/by-id/` preferred, and
  re-discovered after USB re-enumeration.
- **SMS** (`gateway/pdu.py`, `gateway/sms.py`) — full 3GPP PDU codec:
  GSM 7-bit and UCS-2, concatenated (long) messages, SCTS timestamps.
  Incoming messages get OTP/verification-code extraction. Sending defaults
  to a **dry-run mode** that writes to modem storage (`AT+CMGW`) without
  transmitting, until you explicitly enable real sends.
- **Calls** (`gateway/calls.py`) — a call state machine for dial, incoming
  call merging (`RING` + `+CLIP` within a window), answer, hangup, reject,
  and DTMF, with `+CLCC` polling to reconcile state.
- **Signaling** (`gateway/signaling.py`, `gateway/protocol.py`) — a
  WebSocket JSON protocol. The first message must be an `auth` command with
  the configured token; clients can pass `last_seq` to replay events missed
  while disconnected. Commands are idempotent: a repeated command `id`
  within 24 h returns the cached result instead of re-issuing AT commands.
- **Store** (`gateway/store.py`) — SQLite for events, messages, call detail
  records, and the idempotency cache.
- **Voicemail** (`gateway/voicemail.py`) — an answering-machine state
  machine with audio/transcription injected as hooks (skeleton, testable).
- **Audio** (`gateway/audio.py`) — the PCM ⇄ WebRTC media-bridge contract
  (8 kHz mono PCM on the modem side, Opus over WebRTC). Interface only;
  every method raises `NotImplementedError` pending the Phase 2
  implementation (aiortc/Pion).
- **iOS app** (`ios/CellBridge/`) — SwiftUI + SwiftData client speaking the
  same protocol: PushKit VoIP push handling, CallKit integration, WebRTC
  audio manager, OTP inbox with one-tap copy, call history and voicemail
  views. Token is stored in the Keychain only. See
  [`ios/CellBridge/README.md`](ios/CellBridge/README.md).

## Project status

| Component | Status |
|---|---|
| AT modem layer, PDU codec, SMS, call state machine, store, signaling | Implemented; covered by tests |
| Test suite | **45 tests pass** against `FakeSerial` (no hardware) |
| Real-hardware acceptance | Script ready (`tools/acceptance.py`, read-only AT checks); **not yet run on a physical module** |
| Voicemail | State machine skeleton with injectable hooks |
| WebRTC audio bridge | Interface stub (Phase 2) |
| iOS app (CellBridge) | Source complete against the protocol; **not yet compiled/tested on device**; APNs/VoIP push sending is Phase 2 on the gateway side |

Hardware baseline is the first-generation DJI Cellular Dongle (QDC507).
Dongle 2 has not been verified on this path — run the acceptance script
before relying on it.

## Quickstart (no hardware needed)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest -q        # 45 tests, all against the fake serial modem
```

## Running against real hardware

On the Raspberry Pi / Linux host with the module attached:

```bash
cp config.example.yaml config.yaml   # set serial port + a strong token
python3 tools/acceptance.py          # read-only hardware pre-check (ATI/CSQ/CREG…)
python -m gateway.main -c config.yaml
```

1. **Pre-check (read-only):** `lsusb` should show `2ca3:4006` or
   `2c7c:0125`; check `/dev/serial/by-id/`; the acceptance script runs
   `ATI`, `AT+CCID`, `AT+CSQ`, `AT+COPS?`, `AT+CREG?`, `AT+CGREG?` plus the
   gateway init sequence and writes a Markdown PASS/FAIL report. It never
   sends SMS or dials.
2. **Init sequence:** on startup the gateway runs
   `ATE0 → AT+CMEE=2 → AT+CPIN? → AT+CLIP=1 → AT+CMGF=0 → AT+CNMI=2,1,0,1,0`
   and verifies the SIM is ready.
3. **Send protection:** `sms.dry_run: true` (the default) makes `sms.send`
   write to modem storage only. Flip it to `false` after end-to-end
   acceptance.

### Signaling protocol sketch

```json
{"v":1,"type":"command","name":"sms.send","id":"<uuid>","device_id":"...","session_id":"",
 "seq":0,"sent_at":"...","expires_at":"...","body":{"to":"+8613800138000","body":"hi","client_message_id":"..."}}
```

Full envelope, command and event names live in `gateway/protocol.py`.

## Repository layout

```
gateway/            Python gateway package
  modem.py          AT session: discovery, command serialization, URC fan-out
  pdu.py            3GPP SMS PDU encode/decode (GSM7 / UCS-2 / long SMS)
  sms.py            SMS send/receive, OTP extraction, dry-run guard
  calls.py          Call state machine (dial/answer/hangup/DTMF)
  signaling.py      WebSocket JSON signaling server (auth, replay, idempotency)
  protocol.py       Wire envelope, command/event names
  store.py          SQLite: events, messages, CDRs, idempotency cache
  bus.py            Internal event bus
  voicemail.py      Voicemail state machine (hook-based audio/transcription)
  audio.py          PCM ⇄ WebRTC media bridge interface (Phase 2)
  main.py           Entry point: python -m gateway.main -c config.yaml
tests/              pytest suite + FakeSerial transport (no hardware needed)
tools/acceptance.py Read-only real-hardware acceptance checks
ios/CellBridge/     iOS app (SwiftUI, PushKit + CallKit, WebRTC)
config.example.yaml Copy to config.yaml and fill in
```

## Roadmap

- Phase 2: WebRTC media bridge (aiortc/Pion) with two-way audio verified on
  real hardware; APNs VoIP push sending from the gateway; WSS/mTLS and TURN
  for access outside the LAN.
- Real-module acceptance run and Dongle 2 verification.

## Responsible use

For personal use with your own SIM card. If you enable auto-answer,
recording, or transcription, review the call-recording and consent laws in
your jurisdiction first, and make any greeting disclose that recording is
taking place.

## License

[MIT](LICENSE)
