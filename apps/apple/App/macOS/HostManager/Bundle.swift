import Foundation
import SevnKit

/// Host manager lifecycle constants and log tailing (D12).
public enum HostBundleInfo {
    public static let versionKey = "bot.sevn.app.host.lastBundleVersion"
    public static let hostLaunchAgentLabel = "bot.sevn.app.host"
    public static let defaultPort = 8787

    public static func version(bundle: Bundle = .main) -> String {
        let short = bundle.infoDictionary?["CFBundleShortVersionString"] as? String ?? "0"
        let build = bundle.infoDictionary?["CFBundleVersion"] as? String ?? "0"
        return "\(short) (\(build))"
    }

    public static func logsDirectory(
        home: URL = TokenFile.defaultHome(),
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> URL {
        if environment["SEVN_HOME"] != nil {
            return home.appendingPathComponent("logs", isDirectory: true)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library", isDirectory: true)
            .appendingPathComponent("Logs", isDirectory: true)
            .appendingPathComponent("sevn", isDirectory: true)
    }

    public static func logTail(lines: Int = 50, directory: URL? = nil) -> String {
        let folder = directory ?? logsDirectory()
        var combined: [String] = []
        for name in ["host.err.log", "host.out.log"] {
            let url = folder.appendingPathComponent(name)
            if let text = try? String(contentsOf: url, encoding: .utf8) {
                let split = text.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
                combined.append(contentsOf: split)
            }
        }
        return combined.suffix(max(0, lines)).joined(separator: "\n")
    }

    public static func truncateLargeLogs(limitBytes: Int = 20 * 1024 * 1024, directory: URL? = nil) {
        let folder = directory ?? logsDirectory()
        for name in ["host.err.log", "host.out.log"] {
            let url = folder.appendingPathComponent(name)
            guard let attributes = try? FileManager.default.attributesOfItem(atPath: url.path),
                  let size = attributes[.size] as? NSNumber, size.intValue > limitBytes else {
                continue
            }
            // Truncate in place to preserve the inode so a running host's existing log file
            // descriptors stay attached to the file instead of an unlinked replacement.
            if let handle = try? FileHandle(forWritingTo: url) {
                try? handle.truncate(atOffset: 0)
                try? handle.close()
            }
        }
    }
}
