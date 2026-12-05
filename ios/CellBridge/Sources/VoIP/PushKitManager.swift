import Foundation
import PushKit

// MARK: - PushKit 管理器
// 职责：注册 VoIP 推送；在 didReceiveIncomingPushWith 里**立即**上报 CallKit，
// 绝不等待任何网络请求（iOS 要求收到 VoIP 推送后必须及时 report，否则 App 会被惩罚）。
// 约定：VoIP 通道只承载真实来电（payload 含 call_id/peer）；短信、同步等走普通 APNs（Phase 2）。
final class PushKitManager: NSObject {
    /// (网关 call_id, 对端号码)
    var onVoIPPush: ((String, String) -> Void)?

    private let registry: PKPushRegistry

    override init() {
        registry = PKPushRegistry(queue: .main)
        super.init()
        registry.delegate = self
        registry.desiredPushTypes = [.voIP]
    }
}

extension PushKitManager: PKPushRegistryDelegate {
    func pushRegistry(_ registry: PKPushRegistry,
                      didUpdate pushCredentials: PKPushCredentials,
                      for type: PKPushType) {
        guard type == .voIP else { return }
        let hex = pushCredentials.token.map { String(format: "%02x", $0) }.joined()
        // 网关 Phase 2 才提供上报 token 的接口；当前仅本地记录
        print("[PushKit] VoIP token: \(hex)")
    }

    func pushRegistry(_ registry: PKPushRegistry,
                      didReceiveIncomingPushWith payload: PKPushPayload,
                      for type: PKPushType,
                      completion: @escaping () -> Void) {
        // 关键：先同步上报 CallKit，再 completion；中间不做任何网络等待
        if type == .voIP,
           let callId = payload.dictionaryPayload["call_id"] as? String,
           let peer = payload.dictionaryPayload["peer"] as? String {
            onVoIPPush?(callId, peer)
        }
        completion()
    }

    func pushRegistry(_ registry: PKPushRegistry,
                      didInvalidatePushTokenFor type: PKPushType) {
        print("[PushKit] token 失效: \(type)")
    }
}
