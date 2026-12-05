import SwiftUI
import SwiftData

// MARK: - 单个会话：气泡 + 发送（走 sms.send）
struct ConversationView: View {
    @EnvironmentObject var coordinator: GatewayCoordinator
    @Query(sort: \ChatMessage.sentAt) var all: [ChatMessage]
    let peer: String
    @State private var input: String = ""

    var messages: [ChatMessage] { all.filter { $0.peer == peer } }

    var body: some View {
        VStack(spacing: 0) {
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 8) {
                        ForEach(messages) { m in
                            HStack {
                                if m.direction == "out" { Spacer() }
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(m.body)
                                        .padding(10)
                                        .background(m.direction == "out" ? Color.blue : Color(.systemGray5))
                                        .foregroundColor(m.direction == "out" ? .white : .primary)
                                        .cornerRadius(12)
                                    if m.direction == "out" {
                                        Text(statusText(m.status))
                                            .font(.caption2)
                                            .foregroundColor(.secondary)
                                    }
                                }
                                if m.direction == "in" { Spacer() }
                            }
                            .id(m.messageId)
                        }
                    }
                    .padding()
                }
                .onChange(of: messages.count) { _, _ in
                    if let last = messages.last {
                        proxy.scrollTo(last.messageId, anchor: .bottom)
                    }
                }
            }
            HStack {
                TextField("输入短信", text: $input, axis: .vertical)
                    .textFieldStyle(.roundedBorder)
                Button("发送") {
                    coordinator.sendSMS(to: peer, text: input)
                    input = ""
                }
                .disabled(input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
            .padding()
        }
        .navigationTitle(peer.isEmpty ? "未知号码" : peer)
        .navigationBarTitleDisplayMode(.inline)
        .onAppear {
            for m in messages where m.direction == "in" && m.status == "received" {
                coordinator.markRead(m)
            }
        }
    }

    private func statusText(_ s: String) -> String {
        switch s {
        case "sending": return "发送中"
        case "submitted": return "已发送"
        case "stored_dry_run": return "已存网关（dry_run 未发出）"
        case "failed": return "发送失败"
        default: return s
        }
    }
}
