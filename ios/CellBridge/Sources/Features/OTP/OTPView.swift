import SwiftUI
import SwiftData
import UIKit

// MARK: - 验证码列表
// 说明：iOS 的"系统级自动填充"（键盘上直接出现验证码建议）是 iPhone 自带
// 蜂窝短信的特权，第三方 App 无法注入。因此这里提供"一键复制"作为
// 兼容且可控的路径：点一下复制，去别处粘贴即可。
struct OTPView: View {
    @Query(sort: \OTPCode.receivedAt, order: .reverse) var codes: [OTPCode]
    @State private var copiedId: String?

    var body: some View {
        NavigationStack {
            List(codes) { item in
                HStack {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(item.code)
                            .font(.system(.title2, design: .monospaced))
                            .fontWeight(.bold)
                        Text("\(item.peer) · \(item.receivedAt, style: .time)")
                            .font(.caption)
                            .foregroundColor(.secondary)
                    }
                    Spacer()
                    Button(copiedId == item.id ? "已复制" : "复制") {
                        UIPasteboard.general.string = item.code
                        copiedId = item.id
                    }
                    .buttonStyle(.bordered)
                    .disabled(copiedId == item.id)
                }
            }
            .navigationTitle("验证码")
            .overlay {
                if codes.isEmpty {
                    ContentUnavailableView("暂无验证码",
                                           systemImage: "key",
                                           description: Text("网关识别到的短信验证码会出现在这里"))
                }
            }
        }
    }
}
