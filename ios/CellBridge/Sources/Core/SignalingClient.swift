import Foundation

// MARK: - 异构 JSON 容器（信封 body 需要）
enum AnyCodable: Codable, Hashable {
    case string(String), int(Int), double(Double), bool(Bool)
    case array([AnyCodable]), dictionary([String: AnyCodable]), null

    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null; return }
        if let v = try? c.decode(Bool.self) { self = .bool(v); return }
        if let v = try? c.decode(Int.self) { self = .int(v); return }
        if let v = try? c.decode(Double.self) { self = .double(v); return }
        if let v = try? c.decode(String.self) { self = .string(v); return }
        if let v = try? c.decode([AnyCodable].self) { self = .array(v); return }
        if let v = try? c.decode([String: AnyCodable].self) { self = .dictionary(v); return }
        throw DecodingError.dataCorruptedError(in: c, debugDescription: "不支持的 JSON 值")
    }

    func encode(to encoder: Encoder) throws {
        var c = encoder.singleValueContainer()
        switch self {
        case .string(let v): try c.encode(v)
        case .int(let v): try c.encode(v)
        case .double(let v): try c.encode(v)
        case .bool(let v): try c.encode(v)
        case .array(let v): try c.encode(v)
        case .dictionary(let v): try c.encode(v)
        case .null: try c.encodeNil()
        }
    }

    var stringValue: String? { if case .string(let v) = self { return v }; return nil }
    var intValue: Int? { if case .int(let v) = self { return v }; return nil }
    var doubleValue: Double? {
        if case .double(let v) = self { return v }
        if case .int(let v) = self { return Double(v) }
        return nil
    }
    var boolValue: Bool? { if case .bool(let v) = self { return v }; return nil }

    static func from(_ value: Any) -> AnyCodable {
        switch value {
        case let v as String: return .string(v)
        case let v as Int: return .int(v)
        case let v as Double: return .double(v)
        case let v as Bool: return .bool(v)
        case let v as [Any]: return .array(v.map { from($0) })
        case let v as [String: Any]: return .dictionary(v.mapValues { from($0) })
        default: return .null
        }
    }
}

// MARK: - 信令信封（与 gateway/protocol.py 严格对齐）
// {v, type, name, id, device_id, session_id, seq, sent_at, expires_at, body}
struct Envelope: Codable {
    var v: Int = 1
    var type: String            // command | event | ack | error
    var name: String
    var id: String
    var device_id: String = ""
    var session_id: String = "" // 呼叫类消息填 call_id
    var seq: Int = 0
    var sent_at: String = ""
    var expires_at: String = ""
    var body: [String: AnyCodable] = [:]
}

// 命令名（与 protocol.py 一致）
enum CommandName {
    static let auth = "auth"
    static let callDial = "call.dial"
    static let callAnswer = "call.answer"
    static let callReject = "call.reject"
    static let callHangup = "call.hangup"
    static let callDTMF = "call.dtmf"
    static let smsSend = "sms.send"
    static let smsDelete = "sms.delete"
    static let smsMarkRead = "sms.mark_read"
    static let deviceSnapshot = "device.snapshot"
    static let mediaOffer = "media.offer"     // Phase 2：网关实现中继后启用
    static let mediaAnswer = "media.answer"
    static let mediaIce = "media.ice"
}

// 事件名（与 protocol.py 一致）
enum EventName {
    static let callIncoming = "call.incoming"
    static let callAlerting = "call.alerting"
    static let callActive = "call.active"
    static let callEnded = "call.ended"
    static let callFailed = "call.failed"
    static let smsReceived = "sms.received"
    static let smsSubmitted = "sms.submitted"
    static let smsFailed = "sms.failed"
    static let deviceSnapshot = "device.snapshot"
    static let deviceHealth = "device.health"
    static let voicemailReady = "voicemail.ready"
    static let voicemailAborted = "voicemail.aborted"
    static let mediaAnswer = "media.answer"
    static let mediaIce = "media.ice"
}

enum GatewayError: Error, LocalizedError {
    case timeout, disconnected, server(code: String, message: String)
    var errorDescription: String? {
        switch self {
        case .timeout: return "网关无响应（超时）"
        case .disconnected: return "与网关断开连接"
        case .server(let code, let message): return "网关错误 \(code): \(message)"
        }
    }
}

// MARK: - WebSocket 信令客户端（URLSessionWebSocketTask，无第三方库）
final class SignalingClient {
    enum State: Equatable {
        case disconnected, connecting, connected, failed(String)
    }

    var onStateChange: ((State) -> Void)?
    var onEvent: ((Envelope) -> Void)?

    /// 断线重连时补事件的起始 seq，由 Coordinator 提供（取本地最大 seq）
    var lastSeqProvider: (() -> Int)?

    private var task: URLSessionWebSocketTask?
    private var urlString: String = ""
    private var token: String = ""
    private var userInitiatedClose = false
    private var state: State = .disconnected { didSet { onStateChange?(state) } }
    private var reconnectDelay: TimeInterval = 2
    private var pingTimer: Timer?

    private struct Pending {
        let pid: UUID
        let name: String
        let matchSession: String
        let matchClientMsgId: String?
        let completion: (Result<[String: AnyCodable], GatewayError>) -> Void
        var timeoutWork: DispatchWorkItem?
    }
    private var pending: [Pending] = []
    private let lock = NSLock()

    private static let iso: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    // MARK: 连接
    func connect(urlString: String, token: String) {
        disconnect()
        self.urlString = urlString
        self.token = token
        self.userInitiatedClose = false
        openSocket()
    }

    func disconnect() {
        userInitiatedClose = true
        pingTimer?.invalidate()
        pingTimer = nil
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        failAllPending(.disconnected)
        setState(.disconnected)
    }

    private func setState(_ s: State) {
        DispatchQueue.main.async { self.state = s }
    }

    private func openSocket() {
        guard let url = URL(string: urlString) else {
            setState(.failed("网关地址无效")); return
        }
        setState(.connecting)
        let session = URLSession(configuration: .default)
        let t = session.webSocketTask(with: url)
        self.task = t
        t.resume()
        receiveLoop()
        startPing()
        sendAuth()
    }

    private func sendAuth() {
        let lastSeq = lastSeqProvider?() ?? 0
        sendCommand(name: CommandName.auth,
                    body: ["token": .string(token), "last_seq": .int(lastSeq)],
                    sessionId: "") { [weak self] result in
            switch result {
            case .success:
                self?.reconnectDelay = 2
                self?.setState(.connected)
            case .failure(let e):
                self?.setState(.failed(e.localizedDescription))
                self?.scheduleReconnect()
            }
        }
    }

    // MARK: 收发
    private func receiveLoop() {
        task?.receive { [weak self] result in
            guard let self else { return }
            switch result {
            case .success(.string(let text)):
                self.handleText(text)
                self.receiveLoop()
            case .success(.data(let data)):
                if let text = String(data: data, encoding: .utf8) { self.handleText(text) }
                self.receiveLoop()
            case .failure:
                self.handleDisconnect()
            @unknown default:
                self.receiveLoop()
            }
        }
    }

    private func handleText(_ text: String) {
        guard let data = text.data(using: .utf8),
              let env = try? JSONDecoder().decode(Envelope.self, from: data) else { return }
        switch env.type {
        case "event":
            DispatchQueue.main.async { self.onEvent?(env) }
        case "ack", "error":
            routeResponse(env)
        default:
            break
        }
    }

    private func routeResponse(_ env: Envelope) {
        lock.lock()
        defer { lock.unlock() }
        // 网关 ack 不回显命令 id：按 (name, session_id) 匹配，
        // sms.send 这类 session 为空的命令再按 body.client_message_id 精确匹配
        let idx = pending.firstIndex { p in
            guard p.name == env.name else { return false }
            if !p.matchSession.isEmpty { return p.matchSession == env.session_id }
            if let cmid = p.matchClientMsgId,
               let ackCmid = env.body["client_message_id"]?.stringValue {
                return cmid == ackCmid
            }
            return env.session_id.isEmpty
        }
        guard let i = idx else { return }
        let p = pending.remove(at: i)
        p.timeoutWork?.cancel()
        // 回调一律回主线程，UI 侧可直接使用
        DispatchQueue.main.async {
            if env.type == "ack" {
                p.completion(.success(env.body))
            } else {
                let code = env.body["code"]?.stringValue ?? "unknown"
                let msg = env.body["message"]?.stringValue ?? ""
                p.completion(.failure(.server(code: code, message: msg)))
            }
        }
    }

    /// 发送命令：每条带全局唯一 id（网关 24h 幂等）与 expires_at（8 秒）
    func sendCommand(name: String,
                     body: [String: AnyCodable],
                     sessionId: String,
                     timeout: TimeInterval = 8,
                     completion: ((Result<[String: AnyCodable], GatewayError>) -> Void)? = nil) {
        var env = Envelope(type: "command", name: name, id: UUID().uuidString,
                           session_id: sessionId)
        env.sent_at = Self.iso.string(from: Date())
        env.expires_at = Self.iso.string(from: Date().addingTimeInterval(timeout))
        env.body = body
        guard let data = try? JSONEncoder().encode(env),
              let text = String(data: data, encoding: .utf8) else {
            completion?(.failure(.disconnected)); return
        }
        if let completion {
            let pid = UUID()
            let work = DispatchWorkItem { [weak self] in
                self?.lock.lock(); defer { self?.lock.unlock() }
                if let i = self?.pending.firstIndex(where: { $0.pid == pid }) {
                    let p = self?.pending.remove(at: i)
                    DispatchQueue.main.async {
                        p?.completion(.failure(.timeout))
                    }
                }
            }
            let clientMsgId = body["client_message_id"]?.stringValue
                ?? body["client_call_id"]?.stringValue
            lock.lock()
            pending.append(Pending(pid: pid, name: name, matchSession: sessionId,
                                   matchClientMsgId: clientMsgId,
                                   completion: completion, timeoutWork: work))
            lock.unlock()
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: work)
        }
        task?.send(.string(text)) { [weak self] error in
            if error != nil { self?.handleDisconnect() }
        }
    }

    private func failAllPending(_ error: GatewayError) {
        lock.lock(); defer { lock.unlock() }
        for p in pending { p.timeoutWork?.cancel(); p.completion(.failure(error)) }
        pending.removeAll()
    }

    // MARK: 保活与重连
    private func startPing() {
        pingTimer?.invalidate()
        pingTimer = Timer.scheduledTimer(withTimeInterval: 25, repeats: true) { [weak self] _ in
            self?.task?.sendPing { error in
                if error != nil { self?.handleDisconnect() }
            }
        }
    }

    private func handleDisconnect() {
        guard !userInitiatedClose else { return }
        failAllPending(.disconnected)
        task = nil
        setState(.disconnected)
        scheduleReconnect()
    }

    private func scheduleReconnect() {
        guard !userInitiatedClose else { return }
        let delay = reconnectDelay
        reconnectDelay = min(reconnectDelay * 2, 30)
        DispatchQueue.global().asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self, !self.userInitiatedClose else { return }
            self.openSocket()
        }
    }
}
