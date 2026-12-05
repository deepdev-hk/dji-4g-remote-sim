import Foundation
import AVFoundation
import WebRTC

// MARK: - WebRTC 音频管理器（纯音频，Opus）
// 依赖 SPM 包 https://github.com/stasel/WebRTC（`import WebRTC`）。
// 媒体信令走网关 WSS：本端发 media.offer，收 media.answer / media.ice。
// 注意：网关 Phase 2 才实现媒体中继，此处按技术方案 §08/§10 的字段实现，
// 网关就绪后即可联调。
final class WebRTCManager: NSObject {
    /// 本端 ICE 候选：(sdp, sdpMLineIndex, sdpMid) —— Coordinator 转发为 media.ice 命令
    var onLocalIceCandidate: ((String, Int32, String?) -> Void)?
    /// 本端 offer 生成后：Coordinator 转发为 media.offer 命令
    var onLocalOffer: ((String) -> Void)?
    var onStatsLine: ((String) -> Void)?

    private let factory: RTCPeerConnectionFactory
    private var peerConnection: RTCPeerConnection?
    private var localAudioTrack: RTCAudioTrack?
    private var callId: String?

    override init() {
        // 注：新版 WebRTC 已自动初始化 SSL，无需再调 RTCPeerConnectionFactory.initialize()
        self.factory = RTCPeerConnectionFactory()
        super.init()
        NotificationCenter.default.addObserver(
            self, selector: #selector(muteChanged(_:)),
            name: .cellBridgeMuteChanged, object: nil)
    }

    deinit {
        NotificationCenter.default.removeObserver(self)
    }

    // MARK: - 建连
    /// 通话进入 active 后调用；本端主动创建 offer（纯音频）
    func start(callId: String) {
        stop()
        self.callId = callId
        let config = RTCConfiguration()
        config.iceServers = [RTCIceServer(urlStrings: ["stun:stun.l.google.com:19302"])]
        config.sdpSemantics = .unifiedPlan
        let pc = factory.peerConnection(
            with: config,
            constraints: RTCMediaConstraints(mandatoryConstraints: nil,
                                             optionalConstraints: nil),
            delegate: self)
        // 本地麦克风音轨
        let audioSource = factory.audioSource(
            with: RTCMediaConstraints(mandatoryConstraints: nil,
                                      optionalConstraints: nil))
        let track = factory.audioTrack(with: audioSource, trackId: "ARDAMSa0")
        pc.add(track, streamIds: ["ARDAMS"])
        self.localAudioTrack = track
        self.peerConnection = pc

        let constraints = RTCMediaConstraints(
            mandatoryConstraints: ["OfferToReceiveAudio": "true"],
            optionalConstraints: nil)
        pc.offer(for: constraints) { [weak self, weak pc] sdp, error in
            guard let self, let pc, let sdp, error == nil else { return }
            pc.setLocalDescription(sdp) { _ in }
            self.onLocalOffer?(sdp.sdp)
        }
    }

    func handleRemoteAnswer(sdp: String) {
        let desc = RTCSessionDescription(type: .answer, sdp: sdp)
        peerConnection?.setRemoteDescription(desc) { error in
            if let error { print("[WebRTC] setRemoteDescription(answer) 失败: \(error)") }
        }
    }

    func addRemoteIceCandidate(sdp: String, lineIndex: Int32, mid: String?) {
        let cand = RTCIceCandidate(sdp: sdp, sdpMLineIndex: lineIndex, sdpMid: mid)
        peerConnection?.add(cand) { error in
            if let error { print("[WebRTC] addIceCandidate 失败: \(error)") }
        }
    }

    func setMuted(_ muted: Bool) {
        localAudioTrack?.isEnabled = !muted
    }

    func stop() {
        peerConnection?.close()
        peerConnection = nil
        localAudioTrack = nil
        callId = nil
    }

    @objc private func muteChanged(_ note: Notification) {
        if let muted = note.object as? Bool { setMuted(muted) }
    }

    // MARK: - 音频会话（CallKit 激活时配置）
    func configureAudioSession(_ audioSession: AVAudioSession) {
        let rtc = RTCAudioSession.sharedInstance()
        rtc.lockForConfiguration()
        do {
            try rtc.setCategory(AVAudioSession.Category.playAndRecord.rawValue)
            try rtc.setMode(AVAudioSession.Mode.voiceChat.rawValue)
            try rtc.setPreferredSampleRate(48000)
        } catch {
            print("[WebRTC] 音频会话配置失败: \(error)")
        }
        rtc.unlockForConfiguration()
    }

    func audioSessionDidActivate(_ audioSession: AVAudioSession) {
        RTCAudioSession.sharedInstance().audioSessionDidActivate(audioSession)
    }

    func audioSessionDidDeactivate(_ audioSession: AVAudioSession) {
        RTCAudioSession.sharedInstance().audioSessionDidDeactivate(audioSession)
    }

    // MARK: - 统计（jitter / 丢包打日志，不采集语音内容）
    func logStats() {
        peerConnection?.statistics { [weak self] report in
            var lines: [String] = []
            for (_, stats) in report.statistics {
                if stats.type == "inbound-rtp" || stats.type == "outbound-rtp" {
                    let values = stats.values
                    let lost = values["packetsLost"].flatMap { "\($0)" } ?? "?"
                    let jitter = values["jitter"].flatMap { "\($0)" } ?? "?"
                    lines.append("\(stats.type) kind=\(values["kind"] ?? "?") lost=\(lost) jitter=\(jitter)")
                }
            }
            let line = lines.isEmpty ? "暂无 rtp 统计" : lines.joined(separator: " | ")
            print("[WebRTC] stats: \(line)")
            self?.onStatsLine?(line)
        }
    }
}

// MARK: - RTCPeerConnectionDelegate
extension WebRTCManager: RTCPeerConnectionDelegate {
    func peerConnection(_ peerConnection: RTCPeerConnection, didChange stateChanged: RTCSignalingState) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didAdd stream: RTCMediaStream) {
        // 纯音频：远端音轨经 RTCAudioSession 自动播放，无需手动渲染
        print("[WebRTC] 远端音频流到达，tracks=\(stream.audioTracks.count)")
    }
    func peerConnection(_ peerConnection: RTCPeerConnection, didRemove stream: RTCMediaStream) {}
    func peerConnectionShouldNegotiate(_ peerConnection: RTCPeerConnection) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didChange newState: RTCIceConnectionState) {
        print("[WebRTC] ICE 连接状态: \(newState.rawValue)")
    }
    func peerConnection(_ peerConnection: RTCPeerConnection, didChange newState: RTCIceGatheringState) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didGenerate candidate: RTCIceCandidate) {
        onLocalIceCandidate?(candidate.sdp, candidate.sdpMLineIndex, candidate.sdpMid)
    }
    func peerConnection(_ peerConnection: RTCPeerConnection, didRemove candidates: [RTCIceCandidate]) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didOpen dataChannel: RTCDataChannel) {}
}
