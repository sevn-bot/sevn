import Foundation
import ServiceManagement

/// W3.2: ask for Screen Recording and Accessibility from the two launch paths,
/// so the operator can check that each prompt names SevnSpike.
enum PermissionProbe {
    static let agentPlist = "com.sevn.spike.probe.plist"
    static let agentLog = "/tmp/bot.sevn.spike.probe.log"

    /// App child path: the app starts the helper as a child process.
    static func askFromApp() -> String {
        let helper = Bundle.main.bundleURL.appendingPathComponent("Contents/MacOS/sevn-helper")
        let process = Process()
        process.executableURL = helper
        process.arguments = ["--request-tcc", "--hold", "45"]
        let pipe = Pipe()
        process.standardOutput = pipe
        do {
            try process.run()
        } catch {
            return "app child: could not start the helper: \(error.localizedDescription)"
        }
        process.waitUntilExit()
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        return "app child:\n" + (String(data: data, encoding: .utf8) ?? "")
    }

    /// Launch agent path: launchd starts the helper from a bundled agent.
    static func askFromAgent() async -> String {
        try? FileManager.default.removeItem(atPath: agentLog)
        let service = SMAppService.agent(plistName: agentPlist)
        if service.status == .enabled {
            try? await service.unregister()
        }
        do {
            try service.register()
        } catch {
            return "launch agent: register failed: \(error.localizedDescription)"
        }
        if service.status == .requiresApproval {
            return "launch agent: allow SevnSpike in System Settings > General > Login Items, then ask again"
        }
        var output = ""
        for _ in 0..<120 {
            try? await Task.sleep(nanoseconds: 500_000_000)
            output = (try? String(contentsOfFile: agentLog, encoding: .utf8)) ?? ""
            if output.contains("accessibility=") {
                break
            }
        }
        try? await Task.sleep(nanoseconds: 45_000_000_000)
        try? await service.unregister()
        return "launch agent:\n" + (output.isEmpty ? "no output\n" : output)
    }
}
