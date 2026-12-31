import AppKit
import SevnContracts
import SevnKit
import SwiftUI

@MainActor
final class ScreenIndicatorController {
    private var window: NSWindow?

    func update(sessions: [String: JSONObject], session: Session) {
        guard !sessions.isEmpty else {
            window?.orderOut(nil)
            window = nil
            return
        }
        let root = ScreenIndicatorView(sessions: sessions, session: session)
        if let window,
           let hosting = window.contentViewController as? NSHostingController<ScreenIndicatorView> {
            hosting.rootView = root
            window.orderFrontRegardless()
            return
        }
        let hosting = NSHostingController(rootView: root)
        let panel = NSWindow(contentViewController: hosting)
        panel.title = "sevn"
        // Not closable: it is the only notice on this Mac that someone sees the screen.
        panel.styleMask = [.titled]
        panel.level = .floating
        panel.isReleasedWhenClosed = false
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.center()
        panel.orderFrontRegardless()
        window = panel
    }
}

private struct ScreenIndicatorView: View {
    let sessions: [String: JSONObject]
    let session: Session
    @State private var errorMessage: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title)
                .font(.headline)
            ForEach(Array(sessions.keys).sorted(), id: \.self) { sessionID in
                if let payload = sessions[sessionID] {
                    HStack {
                        Text(description(payload))
                            .font(.caption)
                        Spacer()
                        Button("Stop") {
                            let botID = payload["bot_id"]?.stringValue ?? ""
                            Task { @MainActor in
                                do {
                                    _ = try await session.calls.screenStopBot(botID: botID)
                                    errorMessage = nil
                                } catch {
                                    errorMessage = error.localizedDescription
                                }
                            }
                        }
                    }
                }
            }
            if let errorMessage {
                Text(errorMessage)
                    .font(.caption)
                    .foregroundStyle(.red)
            }
        }
        .padding(12)
        .frame(width: 320)
    }

    private var title: String {
        let controlling = sessions.values.contains { $0["control"]?.boolValue == true }
        return controlling
            ? "Sevn is viewing and controlling this screen"
            : "Sevn is viewing this screen"
    }

    private func description(_ payload: JSONObject) -> String {
        let source = payload["source"]?.stringValue ?? "screen"
        let mode = payload["mode"]?.stringValue ?? "view"
        return "\(source) · \(mode)"
    }
}
