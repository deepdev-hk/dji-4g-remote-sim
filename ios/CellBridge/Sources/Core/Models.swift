import Foundation
import SwiftData

// MARK: - 通话记录（对应网关 calls 表 / call.* 事件）
@Model
final class CallRecord {
    @Attribute(.unique) var callId: String   // 网关 call_id
    var direction: String                    // in | out
    var peer: String                         // 对端号码
    var state: String                        // DIALING/ALERTING/ACTIVE/ENDED/FAILED…
    var startedAt: Date
    var endedAt: Date?
    var cause: String

    init(callId: String, direction: String, peer: String,
         state: String, startedAt: Date = Date(),
         endedAt: Date? = nil, cause: String = "") {
        self.callId = callId
        self.direction = direction
        self.peer = peer
        self.state = state
        self.startedAt = startedAt
        self.endedAt = endedAt
        self.cause = cause
    }
}

// MARK: - 短信（对应网关 messages 表 / sms.* 事件）
@Model
final class ChatMessage {
    @Attribute(.unique) var messageId: String // 网关 message_id
    var direction: String                    // in | out
    var peer: String                         // 对端号码
    var body: String
    var status: String                       // received/sending/submitted/stored_dry_run/failed/read
    var sentAt: Date
    var otpCode: String?
    var otpConfidence: Double

    init(messageId: String, direction: String, peer: String, body: String,
         status: String, sentAt: Date = Date(),
         otpCode: String? = nil, otpConfidence: Double = 0) {
        self.messageId = messageId
        self.direction = direction
        self.peer = peer
        self.body = body
        self.status = status
        self.sentAt = sentAt
        self.otpCode = otpCode
        self.otpConfidence = otpConfidence
    }
}

// MARK: - 验证码（sms.received 事件中 otp_code 置信度达标即落库）
@Model
final class OTPCode {
    @Attribute(.unique) var id: String
    var code: String
    var confidence: Double
    var peer: String
    var messageId: String
    var receivedAt: Date

    init(id: String = UUID().uuidString, code: String, confidence: Double,
         peer: String, messageId: String, receivedAt: Date = Date()) {
        self.id = id
        self.code = code
        self.confidence = confidence
        self.peer = peer
        self.messageId = messageId
        self.receivedAt = receivedAt
    }
}

// MARK: - 答录机留言（对应 voicemail.ready 事件）
@Model
final class Voicemail {
    @Attribute(.unique) var id: String
    var callId: String
    var peer: String
    var transcript: String
    var audioPath: String   // Phase 2 网关下发可访问 URL 后再接播放
    var createdAt: Date

    init(id: String, callId: String, peer: String,
         transcript: String, audioPath: String, createdAt: Date = Date()) {
        self.id = id
        self.callId = callId
        self.peer = peer
        self.transcript = transcript
        self.audioPath = audioPath
        self.createdAt = createdAt
    }
}
