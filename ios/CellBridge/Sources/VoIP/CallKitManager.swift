import Foundation
import CallKit
import AVFoundation

// MARK: - CallKit 管理器
// 维护「网关 call_id ↔ 本地 UUID」映射；把系统通话动作翻译成网关命令。
// 约定（与技术方案 §11 一致）：
// - answer action：先发 call.answer，等 call.active 事件才 fulfill（不等就 fulfill 会误计时）
// - end action：发 call.hangup，ack 后 fulfill；远端挂断由 call.ended 事件驱动 reportCall
final class CallKitManager: NSObject {
    /// 命令发送器：(name, body, sessionId, completion) —— 由 Coordinator 注入
    var commandSender: ((String, [String: AnyCodable], String,
                         @escaping (Result<[String: AnyCodable], GatewayError>) -> Void) -> Void)?
    var onAudioSessionActivated: ((AVAudioSession) -> Void)?
    var onAudioSessionDeactivated: ((AVAudioSession) -> Void)?

    private let provider: CXProvider
    private let callController = CXCallController()

    private var uuidByCallId: [String: UUID] = [:]
    private var callIdByUUID: [UUID: String] = [:]
    private var pendingAnswers: [UUID: CXAnswerCallAction] = [:]
    private var userEndedCallIds: Set<String> = []
    private var reportedIncoming: Set<String> = []
    private let lock = NSLock()

    override init() {
        let config = CXProviderConfiguration()
        config.maximumCallGroups = 1
        config.maximumCallsPerCallGroup = 1
        config.supportedHandleTypes = [.phoneNumber]
        config.supportsVideo = false
        self.provider = CXProvider(configuration: config)
        super.init()
        provider.setDelegate(self, queue: .main)
    }

    // MARK: - 远端事件入口（Coordinator 调用）

    /// 来电上报（PushKit 回调或 call.incoming 事件）
    /// 同一 call_id 只上报一次：PushKit 唤醒后 WSS 重连会再收到 call.incoming 事件
    func reportIncoming(callId: String, peer: String) {
        lock.lock()
        if reportedIncoming.contains(callId) { lock.unlock(); return }
        reportedIncoming.insert(callId)
        lock.unlock()
        let uuid = registerMapping(callId: callId)
        let update = CXCallUpdate()
        update.remoteHandle = CXHandle(type: .phoneNumber, value: peer)
        update.hasVideo = false
        provider.reportNewIncomingCall(with: uuid, update: update) { error in
            if let error { print("[CallKit] 上报来电失败: \(error)") }
        }
    }

    /// 网关 call.active 到达：fulfill 之前暂存的 answer action
    func fulfillAnswer(callId: String) {
        lock.lock(); defer { lock.unlock() }
        guard let uuid = uuidByCallId[callId],
              let action = pendingAnswers.removeValue(forKey: uuid) else { return }
        action.fulfill()
    }

    /// 远端挂断/失败：结束系统通话
    func reportRemoteEnded(callId: String, reason: CXCallEndedReason = .remoteEnded) {
        lock.lock()
        guard let uuid = uuidByCallId[callId] else { lock.unlock(); return }
        let userEnded = userEndedCallIds.contains(callId)
        lock.unlock()
        if userEnded { cleanup(callId: callId); return }  // 用户已挂断，避免重复上报
        provider.reportCall(with: uuid, endedAt: Date(), reason: reason)
        cleanup(callId: callId)
    }

    // MARK: - 本地发起（UI 调用）

    /// 拨号：先建 CXStartCallAction，perform 里再发 call.dial
    func startOutgoing(to peer: String) {
        let uuid = UUID()
        let handle = CXHandle(type: .phoneNumber, value: peer)
        let action = CXStartCallAction(call: uuid, handle: handle)
        action.contactIdentifier = peer
        let transaction = CXTransaction(action: action)
        callController.request(transaction) { error in
            if let error { print("[CallKit] 拨号请求失败: \(error)") }
        }
    }

    /// 通话中挂断（UI 按钮）
    func endCall(callId: String) {
        lock.lock(); guard let uuid = uuidByCallId[callId] else { lock.unlock(); return }; lock.unlock()
        let action = CXEndCallAction(call: uuid)
        callController.request(CXTransaction(action: action)) { error in
            if let error { print("[CallKit] 挂断请求失败: \(error)") }
        }
    }

    // MARK: - 内部
    private func registerMapping(callId: String) -> UUID {
        lock.lock(); defer { lock.unlock() }
        if let uuid = uuidByCallId[callId] { return uuid }
        let uuid = UUID()
        uuidByCallId[callId] = uuid
        callIdByUUID[uuid] = callId
        return uuid
    }

    private func cleanup(callId: String) {
        lock.lock(); defer { lock.unlock() }
        if let uuid = uuidByCallId.removeValue(forKey: callId) {
            callIdByUUID.removeValue(forKey: uuid)
            pendingAnswers.removeValue(forKey: uuid)
        }
        userEndedCallIds.remove(callId)
        reportedIncoming.remove(callId)
    }

    private func callId(for uuid: UUID) -> String? {
        lock.lock(); defer { lock.unlock() }
        return callIdByUUID[uuid]
    }
}

// MARK: - CXProviderDelegate
extension CallKitManager: CXProviderDelegate {
    func providerDidReset(_ provider: CXProvider) {
        lock.lock()
        for (_, action) in pendingAnswers { action.fail() }
        pendingAnswers.removeAll()
        uuidByCallId.removeAll(); callIdByUUID.removeAll()
        userEndedCallIds.removeAll(); reportedIncoming.removeAll()
        lock.unlock()
    }

    func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
        guard let callId = callId(for: action.callUUID) else { action.fail(); return }
        lock.lock(); pendingAnswers[action.callUUID] = action; lock.unlock()
        commandSender?(CommandName.callAnswer, ["call_id": .string(callId)], callId) { [weak self] result in
            if case .failure = result {
                self?.lock.lock()
                let pending = self?.pendingAnswers.removeValue(forKey: action.callUUID)
                self?.lock.unlock()
                pending?.fail()
            }
            // 成功时不立即 fulfill：等 Coordinator 收到 call.active 事件后调用 fulfillAnswer
        }
        // 兜底：15 秒没等到 call.active 则 fail，避免 action 悬挂
        DispatchQueue.main.asyncAfter(deadline: .now() + 15) { [weak self] in
            self?.lock.lock()
            let pending = self?.pendingAnswers.removeValue(forKey: action.callUUID)
            self?.lock.unlock()
            pending?.fail()
        }
    }

    func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        guard let callId = callId(for: action.callUUID) else { action.fulfill(); return }
        lock.lock(); userEndedCallIds.insert(callId); lock.unlock()
        commandSender?(CommandName.callHangup, ["call_id": .string(callId)], callId) { [weak self] _ in
            action.fulfill()
            self?.cleanup(callId: callId)
        }
    }

    func provider(_ provider: CXProvider, perform action: CXStartCallAction) {
        let peer = action.handle?.value ?? ""
        let clientCallId = action.callUUID.uuidString
        commandSender?(CommandName.callDial,
                       ["to": .string(peer), "client_call_id": .string(clientCallId)],
                       "") { [weak self] result in
            switch result {
            case .success(let body):
                if let callId = body["call_id"]?.stringValue {
                    // 网关 call_id ↔ 本次拨号的本地 UUID 建立映射
                    self?.lock.lock()
                    self?.uuidByCallId[callId] = action.callUUID
                    self?.callIdByUUID[action.callUUID] = callId
                    self?.lock.unlock()
                    action.fulfill()
                } else {
                    action.fail()
                }
            case .failure:
                action.fail()
            }
        }
    }

    func provider(_ provider: CXProvider, perform action: CXSetMutedCallAction) {
        // 静音只作用于本地 WebRTC 音轨；网关无对应命令
        NotificationCenter.default.post(name: .cellBridgeMuteChanged,
                                        object: action.isMuted)
        action.fulfill()
    }

    func provider(_ provider: CXProvider, perform action: CXPlayDTMFCallAction) {
        guard let callId = callId(for: action.callUUID) else { action.fail(); return }
        commandSender?(CommandName.callDTMF,
                       ["call_id": .string(callId), "digit": .string(action.digits)],
                       callId) { _ in action.fulfill() }
    }

    func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {
        onAudioSessionActivated?(audioSession)
    }

    func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {
        onAudioSessionDeactivated?(audioSession)
    }
}

extension Notification.Name {
    static let cellBridgeMuteChanged = Notification.Name("cellBridgeMuteChanged")
}
