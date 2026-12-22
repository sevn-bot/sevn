import SwiftUI

struct ContentView: View {
    @State private var statusText = "Status: —"
    @State private var probeText = ""
    @State private var asking = false

    var body: some View {
        VStack(spacing: 16) {
            Text("SevnSpike")
                .font(.title)
            Text(statusText)
            HStack(spacing: 12) {
                Button("Start") { start() }
                Button("Stop") { stop() }
                Button("Status") { refresh() }
            }
            HStack(spacing: 12) {
                Button("Ask permissions (app)") { askApp() }
                Button("Ask permissions (agent)") { askAgent() }
            }
            .disabled(asking)
            Text(probeText)
                .font(.system(.caption, design: .monospaced))
                .textSelection(.enabled)
        }
        .padding(24)
        .frame(minWidth: 420, minHeight: 240)
        .task {
            refresh()
            let args = CommandLine.arguments
            if args.contains("--ask-app") {
                askApp()
            } else if args.contains("--ask-agent") {
                askAgent()
            }
        }
    }

    private func start() {
        let code = HostService.register()
        statusText = code == 0 ? "Start requested" : "Start failed"
        refresh()
    }

    private func stop() {
        let code = HostService.unregister()
        statusText = code == 0 ? "Stop requested" : "Stop failed"
        refresh()
    }

    private func askApp() {
        asking = true
        probeText = "Asking from the app… answer the prompts"
        Task.detached {
            let text = PermissionProbe.askFromApp()
            await MainActor.run {
                probeText = text
                asking = false
            }
        }
    }

    private func askAgent() {
        asking = true
        probeText = "Asking from the launch agent… answer the prompts"
        Task {
            probeText = await PermissionProbe.askFromAgent()
            asking = false
        }
    }

    private func refresh() {
        Task {
            let code = await HostService.healthStatus()
            statusText = code == 200 ? "Status: ok" : "Status: down"
        }
    }
}
