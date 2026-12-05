import SwiftUI
import SwiftData

// MARK: - 通话记录 + 拨号
struct CallHistoryView: View {
    @EnvironmentObject var coordinator: GatewayCoordinator
    @Query(sort: \CallRecord.startedAt, order: .reverse) var records: [CallRecord]
    @State private var dialText: String = ""

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                // 拨号条
                HStack {
                    TextField("输入号码拨打", text: $dialText)
                        .keyboardType(.phonePad)
                        .textFieldStyle(.roundedBorder)
                    Button {
                        coordinator.dial(to: dialText)
                        dialText = ""
                    } label: {
                        Image(systemName: "phone.fill")
                            .foregroundColor(.white)
                            .padding(10)
                            .background(Color.green)
                            .clipShape(Circle())
                    }
                    .disabled(dialText.trimmingCharacters(in: .whitespaces).isEmpty)
                }
                .padding()

                List(records) { rec in
                    HStack {
                        Image(systemName: rec.direction == "in" ? "phone.arrow.down.left" : "phone.arrow.up.right")
                            .foregroundColor(rec.direction == "in" ? .blue : .green)
                        VStack(alignment: .leading) {
                            Text(rec.peer.isEmpty ? "未知号码" : rec.peer)
                                .font(.headline)
                            Text("\(stateText(rec.state)) · \(rec.startedAt, style: .date)")
                                .font(.caption)
                                .foregroundColor(.secondary)
                        }
                        Spacer()
                        Button {
                            coordinator.dial(to: rec.peer)
                        } label: {
                            Image(systemName: "phone")
                        }
                        .disabled(rec.peer.isEmpty)
                    }
                }
            }
            .navigationTitle("通话")
            .sheet(item: $coordinator.activeCall) { call in
                ActiveCallView(call: call)
            }
        }
    }

    private func stateText(_ s: String) -> String {
        switch s {
        case "INCOMING": return "未接来电"
        case "DIALING", "ALERTING": return "已拨出"
        case "ACTIVE": return "通话中"
        case "ENDED": return "已结束"
        case "FAILED": return "失败"
        default: return s
        }
    }
}
