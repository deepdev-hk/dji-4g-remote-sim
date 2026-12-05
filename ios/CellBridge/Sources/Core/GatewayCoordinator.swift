import Foundation
import SwiftData
import CallKit
import Combine

// MARK: - 活跃通话（UI 展示用）
struct ActiveCallInfo: Identifiable, Equatable {
    let id: String        // 网关 call_id
    let peer: String
    let direction: String // in | out
    var state: String     // 来电/正在呼叫/通话中
}

// MARK: - 总协调器：把网关事件路由到 CallKit / SwiftData / WebRTC
@MainActor
final class GatewayCoordinator: ObservableObject {
    @Published var connectionText: String = "未连接"
    @Published var activeCall: ActiveCallInfo?
    @Published var deviceId: String = ""

    let signaling = SignalingClient()
    let callKit = CallKitManager()
    let pushKit = PushKitManager()
    let webrtc = WebRTCManager()

    private let context: ModelContext
    private var lastSeq: Int {
        didSet { UserDefaults.standard.set(lastSeq, forKey: "cellbridge.lastSeq") }
    }

    private static let iso: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    init(context: ModelContext) {
        self.context = context
        self.lastSeq = UserDefaults.standard.integer(forKey: "cellbridge.lastSeq")

        signaling.lastSeqProvider = { [weak self] in self?.lastSeq ?? 0 }
        signaling.onStateChange = { [weak self] state in
            Task { @MainActor in self?.applyState(state) }
        }
        signaling.onEvent = { [weak self] env in
            Task { @MainActor in self?.handleEvent(env) }
        }

        // CallKit 动作 → 网关命令
        callKit.commandSender = { [weak self] name, body, sessionId, completion in
            self?.signaling.sendCommand(name: name, body: body,
                                        sessionId: sessionId, completion: completion)
        }
        callKit.onAudioSessionActivated = { [weak self] session in
            self?.webrtc.configureAudioSession(session)
            self?.webrtc.audioSessionDidActivate(session)
        }
        callKit.onAudioSessionDeactivated = { [weak self] session in
            self?.webrtc.audioSessionDidDeactivate(session)
        }

        // PushKit 来电：立即上报 CallKit，同时尝试恢复信令连接
        pushKit.onVoIPPush = { [weak self] callId, peer in
            self?.callKit.reportIncoming(callId: callId, peer: peer)
            self?.ensureConnected()
        }

        // WebRTC 媒体信令 → 网关（Phase 2 网关实现中继后生效）
        webrtc.onLocalOffer = { [weak self] sdp in
            guard let callId = self?.activeCall?.id else { return }
            self?.signaling.sendCommand(name: CommandName.mediaOffer,
                                        body: ["call_id": .string(callId), "sdp": .string(sdp)],
                                        sessionId: callId)
        }
        webrtc.onLocalIceCandidate = { [weak self] sdp, lineIndex, mid in
            guard let callId = self?.activeCall?.id else { return }
            var body: [String: AnyCodable] = [
                "call_id": .string(callId),
                "candidate": .string(sdp),
                "sdpMLineIndex": .int(Int(lineIndex)),
            ]
            if let mid { body["sdpMid"] = .string(mid) }
            self?.signaling.sendCommand(name: CommandName.mediaIce, body: body,
                                        sessionId: callId)
        }
    }

    // MARK: - 连接
    func connect() {
        guard let url = KeychainStore.shared.load(for: .gatewayURL),
              let token = KeychainStore.shared.load(for: .gatewayToken),
              !url.isEmpty, !token.isEmpty else {
            connectionText = "请先在设置页填写网关地址和 Token"
            return
        }
        signaling.connect(urlString: url, token: token)
    }

    func disconnect() { signaling.disconnect() }

    private func ensureConnected() {
        // 已连接则不动；否则按设置页配置重连
        connect()
    }

    private func applyState(_ state: SignalingClient.State) {
        switch state {
        case .disconnected: connectionText = "未连接"
        case .connecting: connectionText = "连接中…"
        case .connected: connectionText = "已连接"
        case .failed(let msg): connectionText = "连接失败：\(msg)"
        }
    }

    // MARK: - 事件路由
    private func handleEvent(_ env: Envelope) {
        if env.seq > lastSeq { lastSeq = env.seq }
        let body = env.body
        let callId = env.session_id
        switch env.name {
        case EventName.callIncoming:
            let peer = body["peer"]?.stringValue ?? ""
            upsertCall(callId: callId, peer: peer, direction: body["direction"]?.stringValue ?? "in",
                       state: "INCOMING")
            callKit.reportIncoming(callId: callId, peer: peer)
            activeCall = ActiveCallInfo(id: callId, peer: peer, direction: "in", state: "来电")
        case EventName.callAlerting:
            updateCallState(callId: callId, state: "ALERTING")
            if activeCall?.id == callId { activeCall?.state = "正在呼叫" }
        case EventName.callActive:
            updateCallState(callId: callId, state: "ACTIVE")
            callKit.fulfillAnswer(callId: callId)
            webrtc.start(callId: callId)
            if activeCall?.id == callId { activeCall?.state = "通话中" }
            else if let rec = fetchCall(callId: callId) {
                activeCall = ActiveCallInfo(id: callId, peer: rec.peer,
                                            direction: rec.direction, state: "通话中")
            }
        case EventName.callEnded, EventName.callFailed:
            let reason: CXCallEndedReason = env.name == EventName.callFailed ? .failed : .remoteEnded
            let cause = body["cause"]?.stringValue ?? ""
            finishCall(callId: callId, state: env.name == EventName.callFailed ? "FAILED" : "ENDED",
                       cause: cause, endedAt: body["ended_at"]?.stringValue)
            callKit.reportRemoteEnded(callId: callId, reason: reason)
            webrtc.stop()
            if activeCall?.id == callId { activeCall = nil }
        case EventName.smsReceived:
            let msgId = body["message_id"]?.stringValue ?? UUID().uuidString
            let peer = body["peer"]?.stringValue ?? ""
            let text = body["body"]?.stringValue ?? ""
            let code = body["otp_code"]?.stringValue
            let conf = body["otp_confidence"]?.doubleValue ?? 0
            let msg = ChatMessage(messageId: msgId, direction: "in", peer: peer, body: text,
                                  status: "received", sentAt: parseDate(body["sent_at"]?.stringValue),
                                  otpCode: code, otpConfidence: conf)
            context.insert(msg)
            if let code, !code.isEmpty, conf >= 0.5 {
                context.insert(OTPCode(code: code, confidence: conf, peer: peer,
                                       messageId: msgId, receivedAt: msg.sentAt))
            }
            save()
        case EventName.smsSubmitted:
            if let msgId = body["message_id"]?.stringValue,
               let rec = fetchMessage(msgId) {
                rec.status = "submitted"; save()
            }
        case EventName.smsFailed:
            let msgId = body["message_id"]?.stringValue
                ?? body["client_message_id"]?.stringValue ?? ""
            if let rec = fetchMessage(msgId) { rec.status = "failed"; save() }
        case EventName.voicemailReady:
            let vm = Voicemail(id: body["id"]?.stringValue ?? UUID().uuidString,
                               callId: body["call_id"]?.stringValue ?? "",
                               peer: body["peer"]?.stringValue ?? "",
                               transcript: body["transcript"]?.stringValue ?? "",
                               audioPath: body["audio_path"]?.stringValue ?? "")
            context.insert(vm); save()
        case EventName.voicemailAborted:
            break // 仅记录日志意义，UI 不展示
        case EventName.deviceSnapshot:
            deviceId = body["device_id"]?.stringValue ?? ""
            if let ac = body["active_call"], case .dictionary(let d) = ac,
               let cid = d["call_id"]?.stringValue {
                let peer = d["peer"]?.stringValue ?? ""
                let dir = d["direction"]?.stringValue ?? "out"
                upsertCall(callId: cid, peer: peer, direction: dir, state: "ACTIVE")
                activeCall = ActiveCallInfo(id: cid, peer: peer, direction: dir, state: "通话中")
            }
        case EventName.deviceHealth:
            break
        case EventName.mediaAnswer:
            if let sdp = body["sdp"]?.stringValue { webrtc.handleRemoteAnswer(sdp: sdp) }
        case EventName.mediaIce:
            if let cand = body["candidate"]?.stringValue {
                let idx = Int32(body["sdpMLineIndex"]?.intValue ?? 0)
                webrtc.addRemoteIceCandidate(sdp: cand, lineIndex: idx,
                                             mid: body["sdpMid"]?.stringValue)
            }
        default:
            break
        }
    }

    // MARK: - UI 调用
    func dial(to peer: String) {
        let trimmed = peer.trimmingCharacters(in: .whitespaces)
        guard !trimmed.isEmpty else { return }
        callKit.startOutgoing(to: trimmed)
        // activeCall 在 call.alerting/active 事件到达后更新
    }

    func hangupActiveCall() {
        if let id = activeCall?.id { callKit.endCall(callId: id) }
    }

    func sendDTMF(_ digit: String) {
        guard let id = activeCall?.id else { return }
        signaling.sendCommand(name: CommandName.callDTMF,
                              body: ["call_id": .string(id), "digit": .string(digit)],
                              sessionId: id)
    }

    func sendSMS(to peer: String, text: String) {
        let clientMsgId = UUID().uuidString
        let msg = ChatMessage(messageId: clientMsgId, direction: "out",
                              peer: peer, body: text, status: "sending")
        context.insert(msg); save()
        signaling.sendCommand(name: CommandName.smsSend,
                              body: ["to": .string(peer), "body": .string(text),
                                     "client_message_id": .string(clientMsgId)],
                              sessionId: "") { [weak self] result in
            Task { @MainActor in
                guard let self, let rec = self.fetchMessage(clientMsgId) else { return }
                switch result {
                case .success(let ackBody):
                    // ack body: {message_id, refs, dry_run}
                    if let serverId = ackBody["message_id"]?.stringValue {
                        rec.messageId = serverId
                    }
                    let dry = ackBody["dry_run"]?.boolValue ?? false
                    rec.status = dry ? "stored_dry_run" : "submitted"
                case .failure:
                    rec.status = "failed"
                }
                self.save()
            }
        }
    }

    func markRead(_ message: ChatMessage) {
        signaling.sendCommand(name: CommandName.smsMarkRead,
                              body: ["message_id": .string(message.messageId)],
                              sessionId: "")
        message.status = "read"; save()
    }

    func deleteMessage(_ message: ChatMessage) {
        signaling.sendCommand(name: CommandName.smsDelete,
                              body: ["message_id": .string(message.messageId)],
                              sessionId: "")
        context.delete(message); save()
    }

    // MARK: - SwiftData 辅助
    private func fetchCall(callId: String) -> CallRecord? {
        let id = callId
        let desc = FetchDescriptor<CallRecord>(predicate: #Predicate { $0.callId == id })
        return try? context.fetch(desc).first
    }

    private func fetchMessage(_ messageId: String) -> ChatMessage? {
        let id = messageId
        let desc = FetchDescriptor<ChatMessage>(predicate: #Predicate { $0.messageId == id })
        return try? context.fetch(desc).first
    }

    private func upsertCall(callId: String, peer: String, direction: String, state: String) {
        if let rec = fetchCall(callId: callId) {
            rec.state = state
            if !peer.isEmpty { rec.peer = peer }
        } else {
            context.insert(CallRecord(callId: callId, direction: direction,
                                      peer: peer, state: state))
        }
        save()
    }

    private func updateCallState(callId: String, state: String) {
        if let rec = fetchCall(callId: callId) { rec.state = state; save() }
    }

    private func finishCall(callId: String, state: String, cause: String, endedAt: String?) {
        if let rec = fetchCall(callId: callId) {
            rec.state = state; rec.cause = cause
            rec.endedAt = parseDate(endedAt)
            save()
        }
    }

    private func save() { try? context.save() }

    private func parseDate(_ iso: String?) -> Date {
        guard let iso, let d = Self.iso.date(from: iso) else { return Date() }
        return d
    }
}
