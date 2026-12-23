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
}
