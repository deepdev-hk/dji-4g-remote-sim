import SwiftUI
import SwiftData

// MARK: - 短信会话列表（按对端号码分组）
struct ConversationsView: View {
    @Query(sort: \ChatMessage.sentAt, order: .reverse) var messages: [ChatMessage]

    var peers: [(peer: String, last: ChatMessage)] {
        var seen: [String: ChatMessage] = [:]
        for m in messages where seen[m.peer] == nil { seen[m.peer] = m }
        return seen.map { ($0.key, $0.value) }.sorted { $0.1.sentAt > $1.1.sentAt }
    }

    var body: some View {
        NavigationStack {
            List(peers, id: \.peer) { item in
                NavigationLink(destination: ConversationView(peer: item.peer)) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(item.peer.isEmpty ? "未知号码" : item.peer)
                            .font(.headline)
                        Text(item.last.body)
                            .font(.subheadline)
                            .foregroundColor(.secondary)
                            .lineLimit(1)
                    }
                }
            }
            .navigationTitle("短信")
        }
    }
}
