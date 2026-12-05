import SwiftUI

// MARK: - 设置：网关地址 / Token / 连接状态
// Token 只存 Keychain，绝不进 UserDefaults。
struct SettingsView: View {
    @EnvironmentObject var coordinator: GatewayCoordinator
    @State private var url: String = ""
    @State private var token: String = ""
    @State private var saved = false

    var body: some View {
        NavigationStack {
            Form {
                Section("网关") {
                    TextField("ws://192.168.1.10:8765", text: $url)
                        .keyboardType(.URL)
                        .autocapitalization(.none)
                        .disableAutocorrection(true)
                    SecureField("Token（与网关 config.yaml 一致）", text: $token)
                    Button("保存") {
                        KeychainStore.shared.save(url.trimmingCharacters(in: .whitespaces),
                                                  for: .gatewayURL)
                        KeychainStore.shared.save(token, for: .gatewayToken)
                        saved = true
                    }
                    .disabled(url.trimmingCharacters(in: .whitespaces).isEmpty || token.isEmpty)
                }

                Section("连接") {
                    HStack {
                        Text("状态")
                        Spacer()
                        Text(coordinator.connectionText)
                            .foregroundColor(.secondary)
                    }
                    if !coordinator.deviceId.isEmpty {
                        HStack {
                            Text("设备")
                            Spacer()
                            Text(coordinator.deviceId)
                                .foregroundColor(.secondary)
                        }
                    }
                    Button("连接") { coordinator.connect() }
                    Button("断开", role: .destructive) { coordinator.disconnect() }
                }

                Section("说明") {
                    Text("网关默认 dry_run=true：发短信只写入模块存储（CMGW），不会真正发出；端到端验收通过后在网关 config.yaml 里关闭。")
                        .font(.footnote)
                        .foregroundColor(.secondary)
                    Text("VoIP 推送与普通 APNs 推送的网关下发端为 Phase 2，当前版本来电依赖 App 在前台/后台时的 WebSocket 长连接。")
                        .font(.footnote)
                        .foregroundColor(.secondary)
                }

                if saved {
                    Section {
                        Text("已保存到 Keychain")
                            .foregroundColor(.green)
                            .onAppear {
                                DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
                                    saved = false
                                }
                            }
                    }
                }
            }
            .navigationTitle("设置")
            .onAppear {
                url = KeychainStore.shared.load(for: .gatewayURL) ?? ""
                // Token 出于安全考虑不回显
            }
        }
    }
}
