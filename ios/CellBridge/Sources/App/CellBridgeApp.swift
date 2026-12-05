import SwiftUI
import SwiftData

// MARK: - App 入口：5 个 Tab（通话 / 短信 / 验证码 / 留言 / 设置）
@main
struct CellBridgeApp: App {
    @StateObject private var coordinator: GatewayCoordinator
    let container: ModelContainer

    init() {
        let schema = Schema([CallRecord.self, ChatMessage.self,
                             OTPCode.self, Voicemail.self])
        let config = ModelConfiguration(isStoredInMemoryOnly: false)
        let container = try! ModelContainer(for: schema, configurations: [config])
        self.container = container
        _coordinator = StateObject(wrappedValue: GatewayCoordinator(context: container.mainContext))
    }

    var body: some Scene {
        WindowGroup {
            TabView {
                CallHistoryView()
                    .tabItem { Label("通话", systemImage: "phone") }
                ConversationsView()
                    .tabItem { Label("短信", systemImage: "message") }
                OTPView()
                    .tabItem { Label("验证码", systemImage: "key") }
                VoicemailListView()
                    .tabItem { Label("留言", systemImage: "voicemail") }
                SettingsView()
                    .tabItem { Label("设置", systemImage: "gearshape") }
            }
            .environmentObject(coordinator)
            .modelContainer(container)
            .onAppear { coordinator.connect() }
        }
    }
}
