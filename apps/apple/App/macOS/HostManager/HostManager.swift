import AppKit
import Combine
import Foundation
import SevnKit

public enum HostStatus: Equatable, Sendable {
    case stopped
    case starting
    case running
    case unhealthy(String)
    case stopping
    case crashLoop
    case requiresApproval

    public var title: String {
        switch self {
        case .stopped: return "Stopped"
        case .starting: return "Starting…"
        case .running: return "Running"
        case .unhealthy(let reason): return reason
        case .stopping: return "Stopping…"
        case .crashLoop: return "Host keeps crashing"
        case .requiresApproval: return "Approval needed in System Settings"
        }
    }
}

@MainActor
public final class HostManager: ObservableObject {
    public static let defaultPlistName = "com.sevn.host.plist"
    public static let maxCrashes = 5
    public static let crashWindow: TimeInterval = 300
    public static let logLineCount = 50

    public let launcher: any LaunchAgentControlling
    public let healthChecker: any HealthChecking
    public let versionProvider: () -> String
    public let defaults: UserDefaults
    public let clock: () -> Date
    public let logReader: (Int) -> String
    public let port: Int
    public let pollInterval: Duration
    public let stopPollInterval: Duration
    public let stopTimeout: Duration

    @Published public private(set) var status: HostStatus = .stopped
    @Published public private(set) var health: HostHealth = .unknown
    @Published public private(set) var crashLogTail: String = ""
    @Published public private(set) var lastError: String?
    @Published public private(set) var crashTimes: [Date] = []
    @Published public var keepRunningInBackground = false
    @Published public private(set) var cliHostRunning = false

    private var pollTask: Task<Void, Never>?
    private var running = false
    private var startingChecks = 0
    private var didStartAgent = false

    public init(
        launcher: any LaunchAgentControlling = SystemLaunchAgent(plistName: HostManager.defaultPlistName),
        healthChecker: any HealthChecking = HTTPHealthChecker(),
        versionProvider: @escaping () -> String = { HostBundleInfo.version() },
        defaults: UserDefaults = .standard,
        clock: @escaping () -> Date = Date.init,
        logReader: @escaping (Int) -> String = { HostBundleInfo.logTail(lines: $0) },
        port: Int = HostBundleInfo.defaultPort,
        pollInterval: Duration = .milliseconds(500),
        stopPollInterval: Duration = .milliseconds(250),
        stopTimeout: Duration = .seconds(10)
    ) {
        self.launcher = launcher
        self.healthChecker = healthChecker
        self.versionProvider = versionProvider
        self.defaults = defaults
        self.clock = clock
        self.logReader = logReader
        self.port = port
        self.pollInterval = pollInterval
        self.stopPollInterval = stopPollInterval
        self.stopTimeout = stopTimeout
    }

    public var localProfile: HostProfile {
        HostProfiles.localDefault(port: port)
    }

    /// Start the host agent, restarting it when the bundle version changed (D10/D12).
    public func start() async {
        HostBundleInfo.truncateLargeLogs()
        let version = versionProvider()
        let previous = defaults.string(forKey: HostBundleInfo.versionKey)
        let versionChanged = previous != nil && previous != version
        if versionChanged {
            try? launcher.unregister()
        }
        do {
            try launcher.register()
            defaults.set(version, forKey: HostBundleInfo.versionKey)
            didStartAgent = true
            lastError = nil
            if launcher.status() == .requiresApproval {
                status = .requiresApproval
                health = .unknown
                startPolling()
                return
            }
            startingChecks = 0
            status = .starting
            health = .starting
            startPolling()
        } catch {
            lastError = String(describing: error)
            status = .requiresApproval
        }
    }

    /// D12: stop = unregister + wait (<= 10 s) for /health to fail.
    public func stop() async {
        running = false
        pollTask?.cancel()
        pollTask = nil
        do {
            try launcher.unregister()
        } catch {
            lastError = String(describing: error)
        }
        status = .stopping
        let deadline = ContinuousClock.now + stopTimeout
        while ContinuousClock.now < deadline {
            let alive = await healthChecker.check(port: port)
            if !alive {
                health = .down
                status = .stopped
                return
            }
            if Task.isCancelled { break }
            try? await Task.sleep(for: stopPollInterval)
        }
        health = .down
        status = .stopped
        if lastError == nil {
            lastError = "Host still answers /health after stop"
        }
    }

    /// D12: Restart button after a crash loop.
    public func restart() async {
        crashTimes = []
        crashLogTail = ""
        lastError = nil
        startingChecks = 0
        do {
            try launcher.register()
            status = .starting
            health = .starting
            startPolling()
        } catch {
            lastError = String(describing: error)
            status = .requiresApproval
        }
    }

    public func refreshNow() async {
        _ = await pollOnce()
    }

    /// D12: quit with "keep running in background" off stops the host; on leaves it.
    public func handleQuit() async {
        if !keepRunningInBackground {
            await stop()
        } else {
            pollTask?.cancel()
            pollTask = nil
        }
    }

    /// Synchronous quit hook for applicationWillTerminate.
    public func handleQuitSync() {
        pollTask?.cancel()
        pollTask = nil
        if !keepRunningInBackground {
            try? launcher.unregister()
        }
    }

    private func startPolling() {
        running = true
        pollTask?.cancel()
        pollTask = Task { [weak self] in
            guard let self else { return }
            while await self.shouldKeepPolling() {
                let keep = await self.pollOnce()
                if !keep { break }
                try? await Task.sleep(for: self.pollInterval)
                if Task.isCancelled { break }
            }
        }
    }

    private func shouldKeepPolling() -> Bool {
        running && !Task.isCancelled
    }

    private func pollOnce() async -> Bool {
        let alive = await healthChecker.check(port: port)
        if alive {
            if launcher.status() == .requiresApproval {
                status = .requiresApproval
                health = .unknown
                return true
            }
            startingChecks = 0
            health = .running
            status = .running
            return true
        }
        switch status {
        case .running:
            health = .down
            status = .unhealthy("Host stopped unexpectedly")
            recordCrash()
            if status == .crashLoop { return false }
            return true
        case .starting:
            startingChecks += 1
            if startingChecks >= 2 {
                health = .down
                status = .unhealthy("Host is not answering")
            }
            return true
        case .stopping, .stopped, .crashLoop:
            return false
        default:
            return true
        }
    }

    private func recordCrash() {
        let now = clock()
        crashTimes.append(now)
        crashTimes = crashTimes.filter { now.timeIntervalSince($0) <= Self.crashWindow }
        if crashTimes.count >= Self.maxCrashes {
            try? launcher.unregister()
            crashLogTail = logReader(Self.logLineCount)
            status = .crashLoop
            health = .down
            running = false
            pollTask?.cancel()
            pollTask = nil
        }
    }

    // MARK: - CLI-installed agent (D12, plan 0025)

    public func detectCLIInstall() async {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = ["sevn", "service", "status"]
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        do {
            try process.run()
            process.waitUntilExit()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            let output = String(data: data, encoding: .utf8) ?? ""
            cliHostRunning = process.terminationStatus == 0
                && (output.contains("active") || output.contains("running"))
        } catch {
            cliHostRunning = false
        }
    }

    /// "Use the app's host": uninstall the CLI agent and register the bundled one.
    public func useAppHost() async {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = ["sevn", "service", "uninstall"]
        try? process.run()
        process.waitUntilExit()
        cliHostRunning = false
        await start()
    }

    /// "Connect to the running host": manage nothing and use the existing local host.
    public func connectToRunningHost() {
        cliHostRunning = false
        status = .running
        health = .running
    }

    public func revealLogs() {
        let directory = HostBundleInfo.logsDirectory()
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        NSWorkspace.shared.activateFileViewerSelecting([directory])
    }
}
