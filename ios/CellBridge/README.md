# CellBridge iOS App

CellBridge 是 DJI 4G 模块远程 SIM 网关的 iPhone 客户端：
家中 SIM 卡插在模块上，App 通过 WebSocket 在 iPhone 上接打电话、收发短信、
识别验证码，并提供答录机留言与通话记录。与网关 `gateway/protocol.py` 的
WSS/JSON 协议严格对齐（信封字段名、命令/事件名、body 字段完全一致）。

技术栈：SwiftUI + SwiftData + URLSessionWebSocketTask（无第三方 WS 库）
+ PushKit + CallKit；音频走 WebRTC（SPM）。

## 1. 环境要求

- Xcode 16+，iOS 17+ 真机（SwiftData 需要 iOS 17；PushKit VoIP 必须真机，模拟器收不到推送）
- Apple Developer 账号（付费，配置 VoIP 推送必需）
- 家中网关已运行（`python -m gateway.main`），且 iPhone 能访问其 WebSocket 地址

## 2. 生成工程

```bash
brew install xcodegen
cd ios/CellBridge
xcodegen generate        # 生成 CellBridge.xcodeproj（不要手写 xcodeproj）
open CellBridge.xcodeproj
```

首次打开后检查 Signing & Capabilities：Team 选你自己的，Bundle ID 建议改为
你自己的反向域名（如 `com.yourname.CellBridge`）。

## 3. 添加 WebRTC（SPM）

`project.yml` 已声明 package 依赖，XcodeGen 生成工程时会自动拉取：

- URL：`https://github.com/stasel/WebRTC`
- 版本：`154.0.0`（community 预编译的 WebRTC.xcframework）
- 代码里 `import WebRTC`，`RTCPeerConnection` 纯音频（Opus）

如需升级版本，改 `project.yml` 里 `packages.WebRTC.version` 后重新
`xcodegen generate`。

## 4. Apple Developer 配置（推送相关）

### 4.1 App ID
1. 前往 [Certificates, Identifiers & Profiles](https://developer.apple.com/account/resources/identifiers/list)
2. 找到你的 App ID（与 Bundle ID 一致），勾选 **Push Notifications** 能力
3. VoIP 推送不需要单独的 App ID 开关，随 Push 能力一起生效

### 4.2 APNs Auth Key（推荐，一处配置同时用于普通推送和 VoIP 推送）
1. Keys 页面 → 创建 Key，勾选 **Apple Push Notifications service (APNs)**
2. 下载 `.p8` 文件（只给一次），记下 **Key ID** 和 **Team ID**
3. 网关侧（Phase 2）发推送时需要：Auth Key(.p8) + Key ID + Team ID + Bundle ID；
   VoIP 推送的 topic 为 `<BundleID>.voip`

> 当前网关原型（Phase 1）尚未实现 APNs/VoIP 推送下发，App 端 PushKit
> 接收逻辑已按最小 payload `{call_id, peer}` 写好，等网关 Phase 2 接入。

### 4.3 本地 entitlement
`CellBridge.entitlements` 中 `aps-environment` 开发期为 `development`，
Archive 发布前改为 `production`（需与 App ID 的推送环境一致）。

## 5. App 内配置

打开 App → 设置页：

- **网关地址**：`ws://<家里主机IP>:8765`（局域网）或 `wss://...`（经 Tailscale/域名+TLS）
- **Token**：与网关 `config.yaml` 里 `signaling.token` 一致
- Token 只存 Keychain（`KeychainStore`），绝不进 UserDefaults

点"连接"，首条消息即 `auth` 命令 `{token, last_seq}`；鉴权通过后网关先下发
`device.snapshot` 事件，再按 `last_seq` 补发断线期间错过的事件。

## 6. 功能与协议对照

| App 功能 | 信令 |
|---|---|
| 拨号 | `call.dial {to, client_call_id}` → ack `{call_id}` |
| 接听 | `call.answer {call_id}` → 等 `call.active` 事件再 fulfill |
| 挂断/拒接 | `call.hangup {call_id}` / `call.reject {call_id}` |
| DTMF | `call.dtmf {call_id, digit}` |
| 发短信 | `sms.send {to, body, client_message_id}`（网关默认 dry_run 只存不发） |
| 删/已读 | `sms.delete` / `sms.mark_read {message_id}` |
| 来电/状态 | 事件 `call.incoming / alerting / active / ended / failed`（session_id=call_id） |
| 短信到达 | 事件 `sms.received {message_id, peer, body, otp_code, otp_confidence, sent_at}` |
| 留言 | 事件 `voicemail.ready {id, call_id, peer, transcript, audio_path}` |
| 媒体 | `media.offer / media.answer / media.ice`（设计文档命名；**网关 Phase 2 才实现中继**，App 端已就绪） |

命令幂等：每条命令带全局唯一 `id`，`expires_at` 为发送后 8 秒；
网关 24h 内对同一 `id` 直接返回缓存结果。

## 7. 已知限制

- 未在此环境编译验证：需 Xcode + 真机实测
- VoIP 推送、普通 APNs 推送的网关下发端是 Phase 2，当前仅 App 端就绪
- 媒体中继（`media.offer/answer/ice`）同上，`WebRTCManager` 已按设计文档字段实现
- 验证码"系统级自动填充"是 iPhone 自带短信的特权，第三方 App 做不到；
  App 内提供"一键复制"（OTP 页有注释说明）
- 留言音频播放为占位按钮，等网关下发可访问的音频 URL 后接
- 最小支持 iOS 17（SwiftData 要求）
