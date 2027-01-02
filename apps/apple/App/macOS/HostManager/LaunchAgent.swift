import Darwin
import Foundation
import ServiceManagement

public enum LaunchAgentStatus: String, Equatable, Sendable {
    case notRegistered
    case enabled
    case requiresApproval
    case notFound
    case unknown
}

public protocol LaunchAgentControlling: AnyObject {
    var plistName: String { get }
    func status() -> LaunchAgentStatus
    func register() throws
    func unregister() throws
    func restart() throws
}

public extension LaunchAgentControlling {
    func restart() throws {
        try unregister()
        try register()
    }
}

/// D1/D2: `com.sevn.host.plist` in `Contents/Library/LaunchAgents` via SMAppService.
public final class SystemLaunchAgent: LaunchAgentControlling {
    public let plistName: String

    public init(plistName: String = "com.sevn.host.plist") {
        self.plistName = plistName
    }

    public func status() -> LaunchAgentStatus {
        let service = SMAppService.agent(plistName: plistName)
        switch service.status {
        case .enabled: return .enabled
        case .requiresApproval: return .requiresApproval
        case .notFound: return .notFound
        case .notRegistered: return .notRegistered
        @unknown default: return .unknown
        }
    }

    public func register() throws {
        let service = SMAppService.agent(plistName: plistName)
        if service.status == .enabled { return }
        do {
            try service.register()
        } catch {
            let nsError = error as NSError
            // kSMErrorAlreadyRegistered
            if nsError.code == 12 { return }
            throw error
        }
    }

    public func unregister() throws {
        let service = SMAppService.agent(plistName: plistName)
        if service.status == .notRegistered || service.status == .notFound { return }
        do {
            try service.unregister()
        } catch {
            let nsError = error as NSError
            // kSMErrorJobNotFound
            if nsError.code == 6 { return }
            throw error
        }
    }

    public func restart() throws {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        process.arguments = [
            "kickstart", "-k", "gui/\(getuid())/\(HostBundleInfo.hostLaunchAgentLabel)",
        ]
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        try process.run()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else {
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            let message = String(data: data, encoding: .utf8) ?? ""
            throw NSError(
                domain: "bot.sevn.host",
                code: Int(process.terminationStatus),
                userInfo: [
                    NSLocalizedDescriptionKey: message.isEmpty
                        ? "launchctl kickstart failed"
                        : message,
                ]
            )
        }
    }
}
