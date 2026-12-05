import SwiftUI
import SwiftData

// MARK: - 答录机留言列表（转写文本展示）
// 音频播放为占位：等网关 Phase 2 下发可直接访问的音频 URL 后再接入播放器。
struct VoicemailListView: View {
    @Query(sort: \Voicemail.createdAt, order: .reverse) var items: [Voicemail]

    var body: some View {
        NavigationStack {
            List(items) { vm in
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Text(vm.peer.isEmpty ? "未知号码" : vm.peer)
                            .font(.headline)
                        Spacer()
                        Text(vm.createdAt, style: .date)
                            .font(.caption)
                            .foregroundColor(.secondary)
                    }
                    if vm.transcript.isEmpty {
                        Text("转写中…")
                            .font(.subheadline)
                            .foregroundColor(.secondary)
                    } else {
                        Text(vm.transcript)
                            .font(.subheadline)
                    }
                    Button {
                        // Phase 2：用 vm.audioPath 播放
                    } label: {
                        Label("播放留言（即将支持）", systemImage: "play.circle")
                    }
                    .disabled(true)
                }
                .padding(.vertical, 4)
            }
            .navigationTitle("留言")
            .overlay {
                if items.isEmpty {
                    ContentUnavailableView("暂无留言",
                                           systemImage: "voicemail",
                                           description: Text("未接来电转答录机后，留言和转写文本会出现在这里"))
                }
            }
        }
    }
}
