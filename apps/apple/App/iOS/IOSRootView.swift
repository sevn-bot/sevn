import SwiftUI

struct IOSRootView: View {
    var body: some View {
        VStack(spacing: 12) {
            Text("sevn")
                .font(.title)
            Text("Open your Mac host on this device from the paired host list.")
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .padding()
        }
        .padding()
    }
}
