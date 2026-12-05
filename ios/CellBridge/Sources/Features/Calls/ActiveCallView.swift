import SwiftUI

// MARK: - 通话中界面（静音 / 拨号盘 DTMF / 挂断）
struct ActiveCallView: View {
    @EnvironmentObject var coordinator: GatewayCoordinator
    let call: ActiveCallInfo
    @State private var muted = false
    @State private var showKeypad = false

    var body: some View {
        VStack(spacing: 24) {
            Spacer()
            Text(call.peer.isEmpty ? "未知号码" : call.peer)
                .font(.largeTitle)
            Text(call.state)
                .foregroundColor(.secondary)
            Spacer()
            if showKeypad {
                LazyVGrid(columns: Array(repeating: GridItem(.flexible()), count: 3)) {
                    ForEach(["1","2","3","4","5","6","7","8","9","*","0","#"], id: \.self) { d in
                        Button(d) { coordinator.sendDTMF(d) }
                            .font(.title)
                            .frame(width: 72, height: 72)
                            .background(Color(.systemGray6))
                            .clipShape(Circle())
                    }
                }
                .padding(.horizontal, 40)
            }
            HStack(spacing: 32) {
                Button {
                    muted.toggle()
                    NotificationCenter.default.post(name: .cellBridgeMuteChanged, object: muted)
                } label: {
                    Image(systemName: muted ? "mic.slash.fill" : "mic.fill")
                        .font(.title2).padding(16)
                        .background(muted ? Color.red.opacity(0.2) : Color(.systemGray6))
                        .clipShape(Circle())
                }
                Button { showKeypad.toggle() } label: {
                    Image(systemName: "circle.grid.3x3.fill")
                        .font(.title2).padding(16)
                        .background(Color(.systemGray6)).clipShape(Circle())
                }
                Button { coordinator.hangupActiveCall() } label: {
                    Image(systemName: "phone.down.fill")
                        .font(.title2).foregroundColor(.white)
                        .padding(20).background(Color.red).clipShape(Circle())
                }
            }
            Spacer()
        }
        .padding()
    }
}
