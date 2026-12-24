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
    case failed(String)
    case requiresApproval

    public var title: String {
        switch self {
        case .stopped: return "Stopped"
        case .starting: return "Starting…"
        case .running: return "Running"
        case .unhealthy(let reason): return reason
        case .stopping: return "Stopping…"
        case .crashLoop: return "Host keeps crashing"
        case .failed(let reason): return reason
        case .requiresApproval: return "Approval needed in System Settings"
        }
    }
}

/// Guards process-lifetime bootstrap so window re-creation cannot re-run host startup.
public struct BootstrapGate: Sendable {
    private var claimed = false

    public init() {}

    public mutating func claim() -> Bool {
        guard !claimed else { return false }
        claimed = true
        return true
    }

    @MainActor
    public static func run(
        _ operation: @escaping @MainActor @Sendable () async -> Void
    ) async {
        await Task { @MainActor in
            await operation()
        }.value
    }
}

@MainActor
public final class HostManager: ObservableObject {
    public static let defaultPlistName = "com.sevn.host.plist"
    public static let maxCrashes = 5
    public static let crashWindow: TimeInterval = 300
    public static let startupGrace: TimeInterval = 30
    // D12: each 30 s without health is one failed restart attempt, longer than launchd's
    // 10 s ThrottleInterval, so a host that never recovers stops after maxCrashes attempts.
    public static let failedAttemptInterval: TimeInterval = 30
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
    public let serviceRunner: @Sendable ([String]) async -> (Int32, String)

    @Published public private(set) var status: HostStatus = .stopped
    @Published public private(set) var health: HostHealth = .unknown
    @Published public private(set) var crashLogTail: String = ""
    @Published public private(set) var lastError: String?
    @Published public private(set) var crashTimes: [Date] = []
    @Published public var keepRunningInBackground = false
    @Published public private(set) var cliHostRunning = false
    @Published public private(set) var cliProfile: HostProfile?
    @Published public private(set) var managesAgent = true

    private var pollTask: Task<Void, Never>?
    private var running = false
    private var pollGeneration = 0
    private var startingChecks = 0
    private var attemptStartedAt: Date?
    private var nextFailureAt: Date?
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
        stopTimeout: Duration = .seconds(10),
        serviceRunner: @escaping @Sendable ([String]) async -> (Int32, String) = { arguments in
            await HostManager.runServiceProcess(arguments)
        }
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
        self.serviceRunner = serviceRunner
    }

    public var localProfile: HostProfile {
        HostProfiles.localDefault(port: port)
    }

    /// A validated local profile for a running CLI-installed host, using the home reported
    /// by `sevn service status --json`.
    nonisolated public static func cliHostProfile(
        home: String?,
        port: Int
    ) -> HostProfile? {
        guard let home, home.hasPrefix("/") else { return nil }
        let directory = URL(fileURLWithPath: home, isDirectory: true).standardizedFileURL
        let profile = HostProfile(
            hostID: "cli",
            name: "CLI host",
            url: "ws://127.0.0.1:\(port)/ws",
            tokenSource: .tokenHome(directory.path),
            kind: .local
        )
        do {
            try profile.validate()
            return profile
        } catch {
            return nil
        }
    }

    /// The app's HostManager only starts/stops the bundled host, so its session must use that
    /// profile even when persisted profiles contain other local hosts (for example Docker).
    public static func managedHostProfile(
        persistedProfiles: [HostProfile],
        localProfile: HostProfile
    ) -> HostProfile {
        _ = persistedProfiles
        return localProfile
    }

    /// Start the host agent, restarting it when the bundle version changed (D10/D12).
    public func start() async {
        if status == .running && managesAgent && didStartAgent { return }
        managesAgent = true
        crashTimes = []
        crashLogTail = ""
        HostBundleInfo.truncateLargeLogs()
        let version = versionProvider()
        let previous = defaults.string(forKey: HostBundleInfo.versionKey)
        let versionChanged = previous != nil && previous != version
        if versionChanged {
            do {
                try launcher.unregister()
            } catch {
                lastError = String(describing: error)
                health = .unknown
                status = .failed("Could not stop old host: \(error.localizedDescription)")
                return
            }
        }
        do {
            if launcher.status() == .enabled {
                let alive = await healthChecker.check(port: port)
                if alive {
                    try launcher.register()
                } else {
                    try launcher.restart()
                }
            } else {
                try launcher.register()
            }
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
            attemptStartedAt = clock()
            nextFailureAt = nil
            status = .starting
            health = .starting
            startPolling()
        } catch {
            lastError = String(describing: error)
            health = .unknown
            status = .failed("Could not start host: \(error.localizedDescription)")
        }
    }

    /// D12: stop = unregister + wait (<= 10 s) for /health to fail.
    @discardableResult
    public func stop() async -> Bool {
        guard managesAgent else {
            lastError = "This host was started by the CLI"
            return false
        }
        stopPolling()
        do {
            try launcher.unregister()
        } catch {
            lastError = String(describing: error)
            status = .failed("Could not stop host: \(error.localizedDescription)")
            return false
        }
        status = .stopping
        let deadline = ContinuousClock.now + stopTimeout
        while ContinuousClock.now < deadline {
            let alive = await healthChecker.check(port: port)
            if !alive {
                health = .down
                status = .stopped
                return true
            }
            if Task.isCancelled { break }
            try? await Task.sleep(for: stopPollInterval)
        }
        health = .running
        status = .unhealthy("Host still answers /health after stop")
        lastError = "Host still answers /health after stop"
        return false
    }

    /// D12: Restart button after a crash loop.
    public func restart() async {
        crashTimes = []
        crashLogTail = ""
        lastError = nil
        startingChecks = 0
        attemptStartedAt = clock()
        nextFailureAt = nil
        do {
            try launcher.register()
            didStartAgent = true
            lastError = nil
            if launcher.status() == .requiresApproval {
                status = .requiresApproval
                health = .unknown
                startPolling()
                return
            }
            status = .starting
            health = .starting
            startPolling()
        } catch {
            lastError = String(describing: error)
            health = .unknown
            status = .failed("Could not start host: \(error.localizedDescription)")
        }
    }

    public func refreshNow() async {
        _ = await pollOnce()
    }

    public func waitForRunning(timeout: Duration = .seconds(30)) async -> Bool {
        if status == .running { return true }
        let deadline = ContinuousClock.now + timeout
        while ContinuousClock.now < deadline {
            if Task.isCancelled { return false }
            switch status {
            case .running:
                return true
            case .failed, .requiresApproval, .stopped, .stopping, .crashLoop:
                return false
            case .starting, .unhealthy:
                break
            }
            try? await Task.sleep(for: .milliseconds(50))
        }
        return status == .running
    }

    /// D12: quit with "keep running in background" off stops the host; on leaves it.
    public func handleQuit() async {
        if !keepRunningInBackground {
            await stop()
        } else {
            stopPolling()
        }
    }

    /// Synchronous quit hook for applicationWillTerminate.
    public func handleQuitSync() {
        guard managesAgent else { return }
        stopPolling()
        if !keepRunningInBackground {
            try? launcher.unregister()
        }
    }

    private func startPolling() {
        running = true
        pollGeneration += 1
        let generation = pollGeneration
        pollTask?.cancel()
        pollTask = Task { [weak self] in
            guard let self else { return }
            while await self.shouldKeepPolling(generation: generation) {
                let keep = await self.pollOnce(generation: generation)
                if !keep { break }
                try? await Task.sleep(for: self.pollInterval)
                if Task.isCancelled { break }
            }
        }
    }

    private func stopPolling() {
        running = false
        pollGeneration += 1
        pollTask?.cancel()
        pollTask = nil
    }

    private func shouldKeepPolling(generation: Int) -> Bool {
        running && pollGeneration == generation && !Task.isCancelled
    }

    private func pollOnce(generation: Int? = nil) async -> Bool {
        let alive = await healthChecker.check(port: port)
        if let generation {
            guard !Task.isCancelled, running, pollGeneration == generation else { return false }
        }
        if alive {
            if launcher.status() == .requiresApproval {
                status = .requiresApproval
                health = .unknown
                return true
            }
            startingChecks = 0
            attemptStartedAt = nil
            nextFailureAt = nil
            health = .running
            status = .running
            return true
        }
        let now = clock()
        switch status {
        case .requiresApproval:
            if launcher.status() == .requiresApproval {
                health = .unknown
                return true
            }
            startingChecks = 0
            attemptStartedAt = now
            nextFailureAt = nil
            status = .starting
            health = .starting
            return true
        case .running:
            health = .down
            status = .unhealthy("Host stopped unexpectedly")
            recordCrash(at: now)
            if status == .crashLoop || isFailedStatus { return false }
            nextFailureAt = now.addingTimeInterval(Self.failedAttemptInterval)
            return true
        case .starting:
            startingChecks += 1
            if startingChecks >= 2 {
                health = .down
                status = .unhealthy("Host is not answering")
            }
            if attemptStartedAt == nil { attemptStartedAt = now }
            evaluateFailedAttempt(now: now)
            if status == .crashLoop || isFailedStatus { return false }
            return true
        case .unhealthy:
            health = .down
            evaluateFailedAttempt(now: now)
            if status == .crashLoop || isFailedStatus { return false }
            return true
        case .stopping, .stopped, .crashLoop, .failed:
            return false
        default:
            return true
        }
    }

    /// D12: one failed attempt is counted per startup grace or launchd restart interval, never
    /// per poll. Repeated failed attempts during one long outage are intentional: every 30 s
    /// without health represents another failed launchd restart, so a host that never recovers
    /// reaches crashLoop after 5 attempts inside the 300 s window (about 150 s from startup).
    private func evaluateFailedAttempt(now: Date) {
        if nextFailureAt == nil {
            let start = attemptStartedAt ?? now
            attemptStartedAt = start
            nextFailureAt = start.addingTimeInterval(Self.startupGrace)
        }
        guard let due = nextFailureAt, now >= due else { return }
        recordCrash(at: now)
        if status != .crashLoop {
            nextFailureAt = now.addingTimeInterval(Self.failedAttemptInterval)
        }
    }

    private var isFailedStatus: Bool {
        if case .failed = status { return true }
        return false
    }

    private func recordCrash(at now: Date) {
        crashTimes.append(now)
        crashTimes = crashTimes.filter { now.timeIntervalSince($0) <= Self.crashWindow }
        if crashTimes.count >= Self.maxCrashes {
            crashLogTail = logReader(Self.logLineCount)
            do {
                try launcher.unregister()
            } catch {
                lastError = String(describing: error)
                status = .failed(
                    "Could not stop crash-looping host: \(error.localizedDescription)"
                )
                health = .down
                stopPolling()
                return
            }
            status = .crashLoop
            health = .down
            stopPolling()
        }
    }

    // MARK: - CLI-installed agent (D12, plan 0025)

    /// Finder-launched apps get a minimal PATH; search the documented install locations too.
    nonisolated public static func serviceCommand(
        arguments: [String],
        environment: [String: String] = ProcessInfo.processInfo.environment,
        homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
        isExecutable: (String) -> Bool = { FileManager.default.isExecutableFile(atPath: $0) }
    ) -> (executable: URL, arguments: [String]) {
        var directories = (environment["PATH"] ?? "").split(separator: ":").map(String.init)
        let home = homeDirectory.path
        directories.append(contentsOf: [
            "\(home)/.local/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "\(home)/.cargo/bin",
        ])
        for directory in directories where !directory.isEmpty {
            let candidate = URL(fileURLWithPath: directory).appendingPathComponent("sevn").path
            if isExecutable(candidate) {
                return (URL(fileURLWithPath: candidate), arguments)
            }
        }
        return (URL(fileURLWithPath: "/usr/bin/env"), ["sevn"] + arguments)
    }

    nonisolated public static func runServiceProcess(_ arguments: [String]) async -> (Int32, String) {
        await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                let process = Process()
                let command = Self.serviceCommand(arguments: arguments)
                process.executableURL = command.executable
                process.arguments = command.arguments
                let pipe = Pipe()
                process.standardOutput = pipe
                process.standardError = pipe
                do {
                    try process.run()
                    let data = pipe.fileHandleForReading.readDataToEndOfFile()
                    process.waitUntilExit()
                    continuation.resume(
                        returning: (
                            process.terminationStatus,
                            String(data: data, encoding: .utf8) ?? ""
                        )
                    )
                } catch {
                    continuation.resume(returning: (127, ""))
                }
            }
        }
    }

    public func detectCLIInstall() async {
        let result = await serviceRunner(["service", "status", "--json"])
        var state: String?
        var home: String?
        var reportedPort: Int?
        if result.0 == 0,
           let data = result.1.data(using: .utf8),
           let body = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            state = body["state"] as? String
            home = body["home"] as? String
            reportedPort = (body["port"] as? NSNumber)?.intValue
        }
        let reportedProfile = Self.cliHostProfile(home: home, port: port)
        if state == "running" {
            if let reportedPort, reportedPort != port {
                cliHostRunning = false
                cliProfile = nil
                return
            }
            let alive = await healthChecker.check(port: port)
            cliHostRunning = alive
            cliProfile = alive ? reportedProfile : nil
            return
        }
        // Finder-launched apps can miss a CLI executable or see `service status` fail even
        // while that launchd agent's host still serves the port. The app's own running agent
        // is the only host that may answer /health without being a CLI conflict.
        let ownsRunningHost: Bool = switch status {
        case .starting, .running, .unhealthy, .stopping, .requiresApproval:
            didStartAgent
        default:
            false
        }
        if ownsRunningHost || launcher.status() == .enabled {
            cliHostRunning = false
            cliProfile = nil
            return
        }
        let alive = await healthChecker.check(port: port)
        cliHostRunning = alive
        cliProfile = alive ? reportedProfile : nil
    }

    /// D12: register/start the bundled agent only when no CLI host is serving the port.
    /// Returns false when the CLI host is running so the caller can present the choice.
    @discardableResult
    public func startUnlessCLIConflict() async -> Bool {
        await detectCLIInstall()
        guard !cliHostRunning else { return false }
        await start()
        return !isFailedStatus
    }

    /// "Use the app's host": uninstall the CLI agent and register the bundled one.
    /// Returns false without starting the session if the CLI host could not be replaced.
    @discardableResult
    public func useAppHost() async -> Bool {
        let result = await serviceRunner(["service", "uninstall"])
        if result.0 != 0 && !result.1.contains("not-installed") {
            let detail = result.1.trimmingCharacters(in: .whitespacesAndNewlines)
            managesAgent = false
            health = .unknown
            lastError = detail.isEmpty ? "Could not uninstall CLI host" : detail
            status = .failed(
                detail.isEmpty
                    ? "Could not uninstall CLI host"
                    : "Could not uninstall CLI host: \(detail)"
            )
            return false
        }
        cliHostRunning = false
        // If the app's own LaunchAgent is already enabled (for example after relaunching
        // while KeepAlive kept the bundled host running), a healthy port belongs to the app,
        // not to a CLI-owned process waiting for launchctl unload to release it.
        if launcher.status() != .enabled {
            // launchctl unload is asynchronous; wait for the CLI-owned process to release
            // the port before registering the bundled agent so its health poll cannot mistake
            // the old host's /health response for the new agent.
            let deadline = ContinuousClock.now + stopTimeout
            var released = false
            while ContinuousClock.now < deadline {
                let alive = await healthChecker.check(port: port)
                if !alive {
                    released = true
                    break
                }
                if Task.isCancelled { break }
                try? await Task.sleep(for: stopPollInterval)
            }
            guard released else {
                managesAgent = false
                health = .running
                status = .failed("CLI host still answers /health after uninstall")
                lastError = "CLI host still answers /health after uninstall"
                return false
            }
        }
        managesAgent = true
        cliProfile = nil
        await start()
        return !isFailedStatus
    }

    /// The message for the "already running" choice. Installs that predate the `home` field in
    /// `service status --json` leave `cliProfile` nil: the app cannot find their token.
    public var cliConflictMessage: String {
        if cliProfile != nil {
            return "A CLI-installed sevn host is serving the port. Choose which host the app manages."
        }
        return "A sevn host is serving the port, but it did not report where its data is, "
            + "so the app cannot sign in to it. Upgrade that install and try again, "
            + "or use the app's host."
    }

    /// "Connect to the running host": manage nothing and use the existing local host.
    /// Returns the profile to connect with, or nil (changing nothing) when the running host
    /// did not report a usable home: the app's own token would be rejected by that host.
    public func connectToRunningHost() -> HostProfile? {
        guard let profile = cliProfile else {
            lastError = cliConflictMessage
            return nil
        }
        cliHostRunning = false
        lastError = nil
        managesAgent = false
        didStartAgent = false
        status = .running
        health = .running
        return profile
    }

    public func revealLogs() {
        let directory = HostBundleInfo.logsDirectory()
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        NSWorkspace.shared.activateFileViewerSelecting([directory])
    }
}
