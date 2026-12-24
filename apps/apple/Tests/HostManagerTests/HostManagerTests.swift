import Combine
import Darwin
import Foundation
import SevnKit
import SevnUI
import SwiftUI
import XCTest

final class FakeLaunchAgent: LaunchAgentControlling {
    let plistName: String
    var statusValue: LaunchAgentStatus = .notRegistered
    var statusAfterRegister: LaunchAgentStatus?
    var registerCount = 0
    var unregisterCount = 0
    var failRegister = false
    var failUnregister = false

    init(plistName: String = "test.sevn.host.plist") {
        self.plistName = plistName
    }

    func status() -> LaunchAgentStatus { statusValue }

    func register() throws {
        registerCount += 1
        if failRegister { throw NSError(domain: "test", code: 1) }
        statusValue = statusAfterRegister ?? .enabled
    }

    func unregister() throws {
        unregisterCount += 1
        if failUnregister { throw NSError(domain: "test", code: 2) }
        statusValue = .notRegistered
    }
}

final class FakeHealthChecker: HealthChecking, @unchecked Sendable {
    private let lock = NSLock()
    private var script: [Bool]
    private var index = 0
    private(set) var checks = 0

    init(_ script: [Bool]) {
        self.script = script
    }

    private func withLock<T>(_ body: () -> T) -> T {
        lock.lock()
        defer { lock.unlock() }
        return body()
    }

    func setScript(_ next: [Bool]) {
        withLock {
            script = next
            index = 0
        }
    }

    var checkCount: Int {
        withLock { checks }
    }

    func check(port: Int) async -> Bool {
        withLock {
            checks += 1
            guard !script.isEmpty else { return false }
            let value = script[min(index, script.count - 1)]
            index += 1
            return value
        }
    }
}

final class DelayedPollHealthChecker: HealthChecking, @unchecked Sendable {
    private let lock = NSLock()
    private var calls = 0
    private var started = false
    private var released = false
    private var waiter: CheckedContinuation<Void, Never>?

    private func withLock<T>(_ body: () -> T) -> T {
        lock.lock()
        defer { lock.unlock() }
        return body()
    }

    var pollStarted: Bool { withLock { started } }

    func release() {
        let continuation = withLock { () -> CheckedContinuation<Void, Never>? in
            released = true
            let waiter = waiter
            self.waiter = nil
            return waiter
        }
        continuation?.resume()
    }

    func check(port: Int) async -> Bool {
        let call = withLock { () -> Int in
            calls += 1
            return calls
        }
        if call == 1 {
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                let resumeNow = withLock { () -> Bool in
                    started = true
                    if released { return true }
                    waiter = continuation
                    return false
                }
                if resumeNow { continuation.resume() }
            }
            return true
        }
        return false
    }
}

final class TestClock: @unchecked Sendable {
    private let lock = NSLock()
    private var current: Date
    private let automaticStep: TimeInterval

    init(
        _ start: Date = Date(timeIntervalSince1970: 1_700_000_000),
        automaticStep: TimeInterval = 0
    ) {
        self.current = start
        self.automaticStep = automaticStep
    }

    func now() -> Date {
        lock.lock()
        defer { lock.unlock() }
        let value = current
        current = current.addingTimeInterval(automaticStep)
        return value
    }

    func advance(_ seconds: TimeInterval) {
        lock.lock()
        defer { lock.unlock() }
        current = current.addingTimeInterval(seconds)
    }
}

final class FakePermissionChecker: PermissionChecking {
    var snapshot: PermissionSnapshot
    var requested: [PermissionKind] = []
    var opened: [PermissionKind] = []

    init(_ snapshot: PermissionSnapshot) {
        self.snapshot = snapshot
    }

    func state() -> PermissionSnapshot { snapshot }

    func request(_ kind: PermissionKind) {
        requested.append(kind)
    }

    func openSettings(_ kind: PermissionKind) {
        opened.append(kind)
    }
}

@MainActor
final class FakeMessageSender: HostMessageSending {
    var sent: [(text: String, botID: String)] = []
    var failure: Error?

    func send(text: String, botID: String) async throws {
        if let failure { throw failure }
        sent.append((text, botID))
    }
}

final class FakeServiceRunner: @unchecked Sendable {
    private let lock = NSLock()
    private var responses: [(Int32, String)]
    private var recorded: [[String]] = []

    init(_ responses: [(Int32, String)]) {
        self.responses = responses
    }

    private func withLock<T>(_ body: () -> T) -> T {
        lock.lock()
        defer { lock.unlock() }
        return body()
    }

    var calls: [[String]] { withLock { recorded } }

    func run(_ arguments: [String]) async -> (Int32, String) {
        withLock {
            recorded.append(arguments)
            return responses.isEmpty ? (0, "") : responses.removeFirst()
        }
    }
}

@MainActor
final class HostManagerTests: XCTestCase {
    private func defaults() -> UserDefaults {
        let suite = "sevn.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        return defaults
    }

    private func makeManager(
        launcher: FakeLaunchAgent,
        checker: any HealthChecking,
        defaults: UserDefaults,
        version: @escaping () -> String = { "1.0 (1)" },
        clock: @escaping () -> Date = Date.init,
        logReader: @escaping (Int) -> String = { _ in "" },
        pollInterval: Duration = .milliseconds(3),
        serviceRunner: @escaping @Sendable ([String]) async -> (Int32, String) = { _ in
            (0, "{\"state\":\"not-installed\"}")
        }
    ) -> HostManager {
        HostManager(
            launcher: launcher,
            healthChecker: checker,
            versionProvider: version,
            defaults: defaults,
            clock: clock,
            logReader: logReader,
            port: 8799,
            pollInterval: pollInterval,
            stopPollInterval: .milliseconds(2),
            stopTimeout: .milliseconds(150),
            serviceRunner: serviceRunner
        )
    }

    func testStartRestartsEnabledButStoppedAgent() async throws {
        let launcher = FakeLaunchAgent()
        launcher.statusValue = .enabled
        let checker = FakeHealthChecker([false, true])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults()
        )
        await manager.start()
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        XCTAssertEqual(launcher.unregisterCount, 1, "enabled stopped agent must be restarted")
        XCTAssertEqual(launcher.registerCount, 1)
        checker.setScript([false])
        await manager.stop()
    }

    func testStartFailureWhenEnabledAgentRestartFailsSurfacesError() async throws {
        let launcher = FakeLaunchAgent()
        launcher.statusValue = .enabled
        launcher.failUnregister = true
        let checker = FakeHealthChecker([false])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults()
        )
        await manager.start()
        guard case .failed(let reason) = manager.status else {
            return XCTFail("expected failed state, got \(manager.status)")
        }
        XCTAssertTrue(reason.contains("Could not start host"), reason)
        XCTAssertNotNil(manager.lastError)
        XCTAssertEqual(launcher.registerCount, 0)
        XCTAssertEqual(launcher.unregisterCount, 1)
    }

    func testStartLeavesHealthyEnabledAgentRunning() async throws {
        let launcher = FakeLaunchAgent()
        launcher.statusValue = .enabled
        let checker = FakeHealthChecker([true])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults()
        )
        await manager.start()
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        XCTAssertEqual(launcher.unregisterCount, 0, "healthy agent must not be restarted")
        XCTAssertEqual(launcher.registerCount, 1)
        checker.setScript([false])
        await manager.stop()
    }

    func testWaitForRunningWaitsForHealthyHost() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([false, false, true])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            pollInterval: .milliseconds(5)
        )
        await manager.start()
        let ready = await manager.waitForRunning(timeout: .seconds(1))
        XCTAssertTrue(ready)
        XCTAssertEqual(manager.status, .running)
        checker.setScript([false])
        await manager.stop()
    }

    func testWaitForRunningReturnsFalseWhenHostStartFails() async throws {
        let launcher = FakeLaunchAgent()
        launcher.failRegister = true
        let manager = makeManager(
            launcher: launcher,
            checker: FakeHealthChecker([false]),
            defaults: defaults()
        )
        await manager.start()
        let ready = await manager.waitForRunning(timeout: .seconds(1))
        XCTAssertFalse(ready)
        guard case .failed = manager.status else {
            return XCTFail("expected failed state, got \(manager.status)")
        }
    }

    func testBootstrapGateAllowsOnlyOneBootstrapPerAppLifetime() {
        var gate = BootstrapGate()
        XCTAssertTrue(gate.claim())
        XCTAssertFalse(gate.claim(), "window reopen must not bootstrap the host twice")
        XCTAssertFalse(gate.claim())
    }

    func testBootstrapRunnerContinuesAfterCallerCancellation() async {
        let clock = TestClock()
        let start = clock.now()
        let task = Task { @MainActor in
            await BootstrapGate.run {
                try? await Task.sleep(for: .milliseconds(30))
                clock.advance(1)
            }
        }
        try? await Task.sleep(for: .milliseconds(10))
        task.cancel()
        await task.value
        XCTAssertEqual(clock.now().timeIntervalSince(start), 1, accuracy: 0.001)
    }

    func testStartWhileRunningPreservesCrashHistoryAndRegistration() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            pollInterval: .seconds(3600)
        )
        await manager.start()
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        checker.setScript([false])
        await manager.refreshNow()
        XCTAssertEqual(manager.crashTimes.count, 1)
        checker.setScript([true])
        await manager.refreshNow()
        XCTAssertEqual(manager.status, .running)
        let registrations = launcher.registerCount
        await manager.start()
        XCTAssertEqual(manager.crashTimes.count, 1, "start while running must not reset crash history")
        XCTAssertEqual(launcher.registerCount, registrations)
        checker.setScript([false])
        await manager.stop()
    }

    func testRequiresApprovalMovesToRunningWhenApproved() async throws {
        let launcher = FakeLaunchAgent()
        launcher.statusAfterRegister = .requiresApproval
        let checker = FakeHealthChecker([true])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            pollInterval: .milliseconds(5)
        )
        await manager.start()
        XCTAssertEqual(manager.status, .requiresApproval)
        launcher.statusValue = .enabled
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        checker.setScript([false])
        await manager.stop()
    }

    func testLaunchAgentRegisterUnregister() async throws {
        let launcher = FakeLaunchAgent(plistName: "test.sevn.host.label")
        let checker = FakeHealthChecker([true])
        let manager = makeManager(launcher: launcher, checker: checker, defaults: defaults())
        XCTAssertEqual(HostManager.defaultPlistName, "com.sevn.host.plist")
        await manager.start()
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        XCTAssertEqual(launcher.registerCount, 1)
        XCTAssertEqual(manager.localProfile.kind, .local)
        XCTAssertEqual(manager.localProfile.tokenSource, .tokenFile(path: nil))
        checker.setScript([false])
        await manager.stop()
        XCTAssertEqual(launcher.unregisterCount, 1)
        XCTAssertEqual(manager.status, .stopped)
    }

    func testRegisterFailureSurfacesErrorState() async throws {
        let launcher = FakeLaunchAgent()
        launcher.failRegister = true
        let manager = makeManager(
            launcher: launcher,
            checker: FakeHealthChecker([true]),
            defaults: defaults()
        )
        await manager.start()
        guard case .failed(let reason) = manager.status else {
            return XCTFail("expected failed state, got \(manager.status)")
        }
        XCTAssertTrue(reason.contains("Could not start host"), reason)
        XCTAssertNotNil(manager.lastError)
        XCTAssertEqual(manager.health, .unknown)
    }

    func testHealthPollingStates() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let manager = makeManager(launcher: launcher, checker: checker, defaults: defaults())
        await manager.start()
        XCTAssertEqual(manager.status, .starting)
        XCTAssertEqual(manager.health, .starting)
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        XCTAssertEqual(manager.health, .running)

        let badLauncher = FakeLaunchAgent()
        let badChecker = FakeHealthChecker([false, false])
        let failing = makeManager(
            launcher: badLauncher,
            checker: badChecker,
            defaults: defaults()
        )
        await failing.start()
        let unhealthy = await waitUntil {
            if case .unhealthy = failing.status { return true }
            return false
        }
        XCTAssertTrue(unhealthy)
        XCTAssertEqual(failing.health, .down)
        await failing.stop()
    }

    func testRestartWhenBundleVersionChanged() async throws {
        let store = defaults()
        store.set("1.0 (1)", forKey: HostBundleInfo.versionKey)
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: store,
            version: { "2.0 (2)" }
        )
        await manager.start()
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        XCTAssertEqual(launcher.unregisterCount, 1, "version change restarts the agent")
        XCTAssertEqual(launcher.registerCount, 1)
        XCTAssertEqual(store.string(forKey: HostBundleInfo.versionKey), "2.0 (2)")
        await manager.stop()

        let sameLauncher = FakeLaunchAgent()
        let sameStore = defaults()
        sameStore.set("2.0 (2)", forKey: HostBundleInfo.versionKey)
        let same = makeManager(
            launcher: sameLauncher,
            checker: FakeHealthChecker([true]),
            defaults: sameStore,
            version: { "2.0 (2)" }
        )
        await same.start()
        let sameRunning = await waitUntil { same.status == .running }
        XCTAssertTrue(sameRunning)
        XCTAssertEqual(sameLauncher.unregisterCount, 0)
        await same.stop()
    }

    func testVersionChangeUnregisterFailureKeepsOldVersionAndFails() async throws {
        let store = defaults()
        store.set("1.0 (1)", forKey: HostBundleInfo.versionKey)
        let launcher = FakeLaunchAgent()
        launcher.statusValue = .enabled
        launcher.failUnregister = true
        let checker = FakeHealthChecker([true])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: store,
            version: { "2.0 (2)" }
        )
        await manager.start()
        guard case .failed(let reason) = manager.status else {
            return XCTFail("expected failed state, got \(manager.status)")
        }
        XCTAssertTrue(reason.contains("Could not stop old host"), reason)
        XCTAssertNotNil(manager.lastError)
        XCTAssertEqual(manager.health, .unknown)
        XCTAssertEqual(store.string(forKey: HostBundleInfo.versionKey), "1.0 (1)")
        XCTAssertEqual(launcher.unregisterCount, 1)
        XCTAssertEqual(launcher.registerCount, 0, "must not register over an enabled old agent")
        XCTAssertEqual(launcher.status(), .enabled)
        XCTAssertEqual(checker.checkCount, 0)
    }

    func testManagedHostProfileIgnoresOtherPersistedLocalHost() async throws {
        let docker = HostProfile(
            hostID: "docker",
            name: "Docker",
            url: "ws://127.0.0.1:8788/ws",
            tokenSource: .keychain(service: "bot.sevn.docker", account: "docker"),
            kind: .local
        )
        let manager = makeManager(
            launcher: FakeLaunchAgent(),
            checker: FakeHealthChecker([true]),
            defaults: defaults()
        )
        let selected = HostManager.managedHostProfile(
            persistedProfiles: [docker],
            localProfile: manager.localProfile
        )
        XCTAssertEqual(selected, manager.localProfile)
        XCTAssertNotEqual(selected, docker)
        XCTAssertEqual(selected.hostID, "local")
        XCTAssertEqual(selected.url, "ws://127.0.0.1:\(manager.port)/ws")
        XCTAssertEqual(selected.kind, .local)
        XCTAssertEqual(selected.tokenSource, .tokenFile(path: nil))
    }

    func testPermissionsGuideReflectsPreflight() async throws {
        let checker = FakePermissionChecker(
            PermissionSnapshot(screenRecording: .notDetermined, accessibility: .denied)
        )
        let model = PermissionsModel(checker: checker, checkInterval: .milliseconds(5))
        XCTAssertEqual(model.state(for: .screenRecording), .notDetermined)
        XCTAssertEqual(model.state(for: .accessibility), .denied)
        XCTAssertTrue(model.steps(for: .accessibility).contains("System Settings"))

        model.request(.screenRecording)
        XCTAssertEqual(checker.requested, [.screenRecording])
        checker.snapshot.screenRecording = .granted
        model.checkAgain()
        XCTAssertEqual(model.state(for: .screenRecording), .granted)

        model.openSystemSettings(.accessibility)
        XCTAssertEqual(checker.opened, [.accessibility])

        checker.snapshot.accessibility = .granted
        model.startMonitoring()
        let granted = await waitUntil { model.state(for: .accessibility) == .granted }
        XCTAssertTrue(granted)
        checker.snapshot.accessibility = .denied
        let revoked = await waitUntil { model.state(for: .accessibility) == .denied }
        XCTAssertTrue(revoked, "a revoke is detected on the next check")
        model.stopMonitoring()
    }

    func testQuickPromptSendsToLastBot() async throws {
        let sender = FakeMessageSender()
        let model = QuickPromptModel(sender: sender, lastBotID: "bot_7")
        XCTAssertEqual(model.hotKey.label, "⌥⌘7")
        model.text = "  summarize today  "
        await model.submit()
        XCTAssertEqual(sender.sent.count, 1)
        XCTAssertEqual(sender.sent.first?.text, "summarize today")
        XCTAssertEqual(sender.sent.first?.botID, "bot_7")
        XCTAssertEqual(model.lastSentBotID, "bot_7")
        XCTAssertEqual(model.text, "")
        XCTAssertNil(model.errorMessage)
    }

    func testRequiresApprovalResolvingMovesToStartupFailurePath() async throws {
        for resolved in [LaunchAgentStatus.enabled, .notRegistered] {
            let launcher = FakeLaunchAgent()
            launcher.statusAfterRegister = .requiresApproval
            let checker = FakeHealthChecker([false])
            let clock = TestClock()
            let manager = makeManager(
                launcher: launcher,
                checker: checker,
                defaults: defaults(),
                clock: { clock.now() },
                pollInterval: .seconds(3600)
            )
            await manager.start()
            XCTAssertEqual(manager.status, .requiresApproval)
            _ = await manager.refreshNow()
            XCTAssertEqual(manager.status, .requiresApproval, "pending approval must keep polling")

            launcher.statusValue = resolved
            _ = await manager.refreshNow()
            XCTAssertEqual(manager.status, .starting, "approval resolved/removed starts normal failure path")
            _ = await manager.refreshNow()
            _ = await manager.refreshNow()
            XCTAssertEqual(manager.status, .unhealthy("Host is not answering"))
            manager.keepRunningInBackground = true
            manager.handleQuitSync()
        }
    }

    func testRestartSurfacesRequiresApproval() async throws {
        let launcher = FakeLaunchAgent()
        launcher.statusAfterRegister = .requiresApproval
        let checker = FakeHealthChecker([true])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults()
        )
        await manager.restart()
        XCTAssertEqual(manager.status, .requiresApproval)
        XCTAssertEqual(manager.health, .unknown)
        XCTAssertEqual(launcher.registerCount, 1)
        try? await Task.sleep(nanoseconds: 20_000_000)
        XCTAssertEqual(manager.status, .requiresApproval)
        manager.keepRunningInBackground = true
        manager.handleQuitSync()
    }

    func testCrashLoopStopsAfterFiveAndShowsLogs() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true, false, true, false, true, false, true, false, true, false])
        let expectedTail = (11...60).map { "log line \($0)" }.joined(separator: "\n")
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            logReader: { count in
                XCTAssertEqual(count, 50)
                return expectedTail
            }
        )
        await manager.start()
        let crashed = await waitUntil(timeout: 5) { manager.status == .crashLoop }
        XCTAssertTrue(crashed, "five crashes within 5 min stop the agent")
        XCTAssertEqual(manager.status.title, "Host keeps crashing")
        XCTAssertEqual(manager.crashLogTail, expectedTail)
        XCTAssertEqual(launcher.unregisterCount, 1)
        XCTAssertEqual(manager.crashTimes.count, 5)

        checker.setScript([true])
        await manager.restart()
        let restarted = await waitUntil { manager.status == .running }
        XCTAssertTrue(restarted)
        XCTAssertEqual(launcher.registerCount, 2)
        XCTAssertTrue(manager.crashTimes.isEmpty)
        await manager.stop()
    }

    func testSlowStartIsNotTreatedAsCrashLoop() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([
            false, false, false, false, false, false, false, false, true,
        ])
        let clock = TestClock(automaticStep: 0.5)
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            clock: { clock.now() }
        )
        await manager.start()
        let settled = await waitUntil(timeout: 2) {
            checker.checkCount >= 9 || manager.status == .crashLoop
        }
        XCTAssertTrue(settled)
        XCTAssertEqual(manager.status, .running, "a slow cold start must become running")
        XCTAssertEqual(launcher.unregisterCount, 0)
        XCTAssertTrue(manager.crashTimes.isEmpty)
        await manager.stop()
    }

    func testSingleOutageCountsOneCrashAndRecovers() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true] + Array(repeating: false, count: 20) + [true])
        let clock = TestClock(automaticStep: 0.5)
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            clock: { clock.now() }
        )
        await manager.start()
        let settled = await waitUntil(timeout: 2) {
            checker.checkCount >= 22 || manager.status == .crashLoop
        }
        XCTAssertTrue(settled)
        XCTAssertEqual(manager.status, .running, "host recovers after one outage")
        XCTAssertEqual(manager.crashTimes.count, 1, "an outage is one crash, not one per poll")
        XCTAssertEqual(launcher.unregisterCount, 0)
        await manager.stop()
    }

    func testStartAfterCrashLoopClearsStaleCrashWindow() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true, false, true, false, true, false, true, false, true, false])
        let tail = "old crash tail"
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            logReader: { _ in tail }
        )
        await manager.start()
        let crashed = await waitUntil(timeout: 5) { manager.status == .crashLoop }
        XCTAssertTrue(crashed)
        XCTAssertEqual(manager.crashTimes.count, HostManager.maxCrashes)
        XCTAssertEqual(manager.crashLogTail, tail)
        XCTAssertEqual(launcher.unregisterCount, 1)

        checker.setScript([true, false])
        await manager.start()
        let freshOutage = await waitUntil(timeout: 1) {
            manager.status == .unhealthy("Host stopped unexpectedly")
                && manager.crashTimes.count == 1
        }
        XCTAssertTrue(freshOutage, "manual start starts a fresh crash window")
        XCTAssertEqual(manager.crashLogTail, "")
        XCTAssertEqual(launcher.unregisterCount, 1)
        await manager.stop()
    }

    func testStartupFailuresReachCrashLoop() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([false])
        let clock = TestClock()
        let tail = "startup failed: config error"
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            clock: { clock.now() },
            logReader: { count in
                XCTAssertEqual(count, 50)
                return tail
            },
            pollInterval: .seconds(3600)
        )
        defer {
            manager.keepRunningInBackground = true
            manager.handleQuitSync()
        }
        await manager.start()
        let initialPoll = await waitUntil(timeout: 1) { checker.checkCount >= 1 }
        XCTAssertTrue(initialPoll)
        XCTAssertEqual(manager.status, .starting)

        for _ in 0..<8 {
            clock.advance(0.5)
            _ = await manager.refreshNow()
        }
        XCTAssertEqual(manager.status, .unhealthy("Host is not answering"))
        XCTAssertTrue(manager.crashTimes.isEmpty, "polls inside startup grace are one start")
        XCTAssertEqual(launcher.unregisterCount, 0)

        // One failed start attempt is counted after the startup grace period.
        clock.advance(26)
        _ = await manager.refreshNow()
        XCTAssertEqual(manager.crashTimes.count, 1)
        XCTAssertEqual(launcher.unregisterCount, 0)

        // A host that never starts keeps failing launchd attempts until crash loop.
        var steps = 0
        while manager.status != .crashLoop && steps < 10 {
            clock.advance(30)
            _ = await manager.refreshNow()
            steps += 1
        }
        XCTAssertEqual(manager.status, .crashLoop)
        XCTAssertEqual(manager.crashTimes.count, HostManager.maxCrashes)
        XCTAssertEqual(launcher.registerCount, 1)
        XCTAssertEqual(launcher.unregisterCount, 1)
        XCTAssertEqual(manager.crashLogTail, tail)
    }

    func testUnregisterFailureDoesNotReportStopped() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let manager = makeManager(launcher: launcher, checker: checker, defaults: defaults())
        await manager.start()
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        launcher.failUnregister = true
        checker.setScript([false])
        let stopped = await manager.stop()
        XCTAssertFalse(stopped)
        guard case .failed(let reason) = manager.status else {
            return XCTFail("expected failed state, got \(manager.status)")
        }
        XCTAssertTrue(reason.contains("Could not stop host"), reason)
        XCTAssertNotNil(manager.lastError)
    }

    func testStopTimeoutReportsHostStillAlive() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let manager = makeManager(launcher: launcher, checker: checker, defaults: defaults())
        await manager.start()
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        let stopped = await manager.stop()
        XCTAssertFalse(stopped)
        XCTAssertEqual(manager.status, .unhealthy("Host still answers /health after stop"))
        XCTAssertEqual(manager.health, .running)
        XCTAssertEqual(manager.lastError, "Host still answers /health after stop")
        XCTAssertEqual(launcher.unregisterCount, 1)
    }

    func testStopWaitsForHealthDown() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let manager = makeManager(launcher: launcher, checker: checker, defaults: defaults())
        await manager.start()
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        checker.setScript([true, true, false])
        await manager.stop()
        XCTAssertEqual(manager.status, .stopped)
        XCTAssertEqual(manager.health, .down)
        XCTAssertGreaterThanOrEqual(checker.checkCount, 4)
        XCTAssertEqual(launcher.unregisterCount, 1)
    }

    func testCLIConflictIsDetectedAndUninstalledBeforeRegistering() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true, false, true])
        let runner = FakeServiceRunner([
            (0, "{\"state\":\"running\",\"exit_code\":null}"),
            (0, "removed /tmp/bot.sevn.host.plist"),
            (0, "{}"),
        ])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        await manager.detectCLIInstall()
        XCTAssertTrue(manager.cliHostRunning)
        XCTAssertEqual(launcher.registerCount, 0, "detecting a CLI host must not start the app agent")
        let usedAppHost = await manager.useAppHost()
        XCTAssertTrue(usedAppHost)
        XCTAssertEqual(runner.calls, [
            ["service", "status", "--json"],
            ["service", "uninstall"],
        ])
        XCTAssertFalse(manager.cliHostRunning)
        XCTAssertEqual(launcher.registerCount, 1)
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        await manager.stop()

        let stoppedRunner = FakeServiceRunner([(0, "{\"state\":\"stopped\"}")])
        let stopped = makeManager(
            launcher: FakeLaunchAgent(),
            checker: FakeHealthChecker([false]),
            defaults: defaults(),
            serviceRunner: { arguments in await stoppedRunner.run(arguments) }
        )
        await stopped.detectCLIInstall()
        XCTAssertFalse(stopped.cliHostRunning)
    }

    func testStartUnlessCLIConflictReturnsFalseWhenBundledStartFails() async throws {
        let launcher = FakeLaunchAgent()
        launcher.failRegister = true
        let runner = FakeServiceRunner([(0, "{\"state\":\"not-installed\"}")])
        let manager = makeManager(
            launcher: launcher,
            checker: FakeHealthChecker([false]),
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        let started = await manager.startUnlessCLIConflict()
        XCTAssertFalse(started)
        guard case .failed(let reason) = manager.status else {
            return XCTFail("expected failed state, got \(manager.status)")
        }
        XCTAssertTrue(reason.contains("Could not start host"), reason)
        XCTAssertNotNil(manager.lastError)
        XCTAssertFalse(manager.cliHostRunning)
        XCTAssertEqual(launcher.registerCount, 1)
    }

    func testDetectCLIInstallRetainsCLIHomeProfile() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let runner = FakeServiceRunner([
            (0, "{\"state\":\"running\",\"exit_code\":null,\"home\":\"/tmp/custom-cli-home\"}"),
        ])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        await manager.detectCLIInstall()
        XCTAssertTrue(manager.cliHostRunning)
        let profile = try XCTUnwrap(manager.cliProfile)
        XCTAssertEqual(profile.hostID, "cli")
        XCTAssertEqual(profile.name, "CLI host")
        XCTAssertEqual(profile.url, "ws://127.0.0.1:8799/ws")
        XCTAssertEqual(profile.kind, .local)
        XCTAssertEqual(profile.tokenSource, .tokenHome("/tmp/custom-cli-home"))
        XCTAssertEqual(launcher.registerCount, 0)
    }

    func testDetectCLIInstallIgnoresRunningServiceOnDifferentPort() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let runner = FakeServiceRunner([
            (0, "{\"state\":\"running\",\"exit_code\":null,\"home\":\"/tmp/custom-cli-home\",\"port\":9000}"),
        ])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        await manager.detectCLIInstall()
        XCTAssertFalse(manager.cliHostRunning)
        XCTAssertNil(manager.cliProfile)
        XCTAssertEqual(checker.checkCount, 0, "other-port service must not probe app port")
        XCTAssertEqual(launcher.registerCount, 0)
    }

    func testDetectCLIInstallConflictsWhenReportedPortMatches() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let runner = FakeServiceRunner([
            (0, "{\"state\":\"running\",\"exit_code\":null,\"home\":\"/tmp/custom-cli-home\",\"port\":8799}"),
        ])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        await manager.detectCLIInstall()
        XCTAssertTrue(manager.cliHostRunning)
        XCTAssertEqual(manager.cliProfile?.tokenSource, .tokenHome("/tmp/custom-cli-home"))
        XCTAssertEqual(checker.checkCount, 1)
    }

    func testStartUnlessCLIConflictRefusesBundledAgentWhenCLIRunning() async throws {
        let launcher = FakeLaunchAgent()
        let runner = FakeServiceRunner([(0, "{\"state\":\"running\"}")])
        let manager = makeManager(
            launcher: launcher,
            checker: FakeHealthChecker([true]),
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        let started = await manager.startUnlessCLIConflict()
        XCTAssertFalse(started)
        XCTAssertTrue(manager.cliHostRunning)
        XCTAssertEqual(launcher.registerCount, 0)
        XCTAssertEqual(manager.status, .stopped)
    }

    func testStartUnlessCLIConflictStartsBundledAgentWithoutCLIHost() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([false, true])
        let runner = FakeServiceRunner([(0, "{\"state\":\"not-installed\"}")])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        let started = await manager.startUnlessCLIConflict()
        XCTAssertTrue(started)
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        XCTAssertEqual(launcher.registerCount, 1)
        XCTAssertGreaterThanOrEqual(checker.checkCount, 2)
        await manager.stop()
    }

    func testStartUnlessCLIConflictProbesHealthWhenStatusFailsOrStops() async throws {
        for runner in [
            FakeServiceRunner([(127, "sevn: command not found")]),
            FakeServiceRunner([(0, "{\"state\":\"stopped\"}")]),
        ] {
            let launcher = FakeLaunchAgent()
            let checker = FakeHealthChecker([true])
            let manager = makeManager(
                launcher: launcher,
                checker: checker,
                defaults: defaults(),
                serviceRunner: { arguments in await runner.run(arguments) }
            )
            let started = await manager.startUnlessCLIConflict()
            XCTAssertFalse(started)
            XCTAssertTrue(manager.cliHostRunning)
            XCTAssertEqual(launcher.registerCount, 0)
            XCTAssertEqual(manager.status, .stopped)
            XCTAssertEqual(runner.calls, [["service", "status", "--json"]])
            XCTAssertEqual(checker.checkCount, 1)
        }
    }

    func testUseAppHostTimesOutIfCLIHostStillAnswersHealth() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let runner = FakeServiceRunner([
            (0, "removed /tmp/bot.sevn.host.plist"),
        ])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        let usedAppHost = await manager.useAppHost()
        XCTAssertFalse(usedAppHost)
        XCTAssertEqual(manager.status, .failed("CLI host still answers /health after uninstall"))
        XCTAssertEqual(manager.health, .running)
        XCTAssertEqual(manager.lastError, "CLI host still answers /health after uninstall")
        XCTAssertFalse(manager.managesAgent)
        XCTAssertEqual(launcher.registerCount, 0)
    }

    func testCrashLoopUnregisterFailureIsSurfaced() async throws {
        let launcher = FakeLaunchAgent()
        launcher.failUnregister = true
        let checker = FakeHealthChecker([true, false, true, false, true, false, true, false, true, false])
        let tail = "crash loop tail"
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            logReader: { _ in tail }
        )
        await manager.start()
        let failed = await waitUntil(timeout: 5) {
            if case .failed = manager.status { return true }
            return false
        }
        XCTAssertTrue(failed, "unregister failure during crash loop must be surfaced")
        guard case .failed(let reason) = manager.status else {
            return XCTFail("expected failed state, got \(manager.status)")
        }
        XCTAssertTrue(reason.contains("Could not stop crash-looping host"), reason)
        XCTAssertNotNil(manager.lastError)
        XCTAssertEqual(manager.health, .down)
        XCTAssertEqual(manager.crashLogTail, tail)
        XCTAssertEqual(manager.crashTimes.count, HostManager.maxCrashes)
        XCTAssertEqual(launcher.unregisterCount, 1)
        XCTAssertEqual(launcher.status(), .enabled)
    }

    func testRelaunchWithOwnEnabledAgentDoesNotReportCLIConflict() async throws {
        let launcher = FakeLaunchAgent()
        launcher.statusValue = .enabled
        let checker = FakeHealthChecker([true])
        let runner = FakeServiceRunner([(0, "{\"state\":\"not-installed\"}")])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        let started = await manager.startUnlessCLIConflict()
        XCTAssertTrue(started, "own enabled bundled agent must not be reported as a CLI conflict")
        XCTAssertFalse(manager.cliHostRunning)
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        XCTAssertEqual(launcher.registerCount, 1)
        checker.setScript([false])
        await manager.stop()
    }

    func testUseAppHostWithOwnEnabledAgentDoesNotWaitForOwnHealthToDrop() async throws {
        let launcher = FakeLaunchAgent()
        launcher.statusValue = .enabled
        let checker = FakeHealthChecker([true])
        let runner = FakeServiceRunner([(0, "not-installed")])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        let usedAppHost = await manager.useAppHost()
        XCTAssertTrue(usedAppHost, "own enabled agent must not wait for its own /health to drop")
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        XCTAssertEqual(launcher.registerCount, 1)
        XCTAssertLessThan(checker.checkCount, 5)
        manager.keepRunningInBackground = true
        manager.handleQuitSync()
    }

    func testTruncateLargeLogsPreservesInodeAndOpenAppendDescriptor() throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-logs-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let url = directory.appendingPathComponent("host.out.log")
        try Data("0123456789".utf8).write(to: url)
        let before = try FileManager.default.attributesOfItem(atPath: url.path)
        let beforeInode = try XCTUnwrap(before[.systemFileNumber] as? NSNumber)
        let fd = Darwin.open(url.path, O_WRONLY | O_APPEND)
        XCTAssertGreaterThanOrEqual(fd, 0)
        defer { Darwin.close(fd) }

        HostBundleInfo.truncateLargeLogs(limitBytes: 5, directory: directory)
        let after = try FileManager.default.attributesOfItem(atPath: url.path)
        let afterInode = try XCTUnwrap(after[.systemFileNumber] as? NSNumber)
        XCTAssertEqual(beforeInode, afterInode, "truncate must preserve the log inode")
        XCTAssertEqual(try Data(contentsOf: url).count, 0)

        let bytes = Array("ok".utf8)
        let written = bytes.withUnsafeBytes { Darwin.write(fd, $0.baseAddress, $0.count) }
        XCTAssertEqual(written, bytes.count)
        XCTAssertEqual(try String(contentsOf: url, encoding: .utf8), "ok")
    }

    func testUseAppHostReturnsFalseWhenBundledStartFails() async throws {
        let launcher = FakeLaunchAgent()
        launcher.failRegister = true
        let runner = FakeServiceRunner([(0, "not-installed")])
        let manager = makeManager(
            launcher: launcher,
            checker: FakeHealthChecker([false]),
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        let usedAppHost = await manager.useAppHost()
        XCTAssertFalse(usedAppHost)
        guard case .failed(let reason) = manager.status else {
            return XCTFail("expected failed state, got \(manager.status)")
        }
        XCTAssertTrue(reason.contains("Could not start host"), reason)
        XCTAssertNotNil(manager.lastError)
        XCTAssertEqual(launcher.registerCount, 1)
    }

    func testUseAppHostFailsVisiblyWhenUninstallFails() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true])
        let runner = FakeServiceRunner([(1, "uninstall denied")])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        let usedAppHost = await manager.useAppHost()
        XCTAssertFalse(usedAppHost)
        XCTAssertEqual(manager.status, .failed("Could not uninstall CLI host: uninstall denied"))
        XCTAssertEqual(manager.health, .unknown)
        XCTAssertEqual(manager.lastError, "uninstall denied")
        XCTAssertFalse(manager.managesAgent)
        XCTAssertEqual(launcher.registerCount, 0)
        XCTAssertEqual(checker.checkCount, 0)
    }

    func testConnectToRunningHostManagesNothing() async throws {
        let launcher = FakeLaunchAgent()
        let runner = FakeServiceRunner([(0, "{\"state\":\"running\",\"home\":\"/tmp/custom-cli-home\"}")])
        let manager = makeManager(
            launcher: launcher,
            checker: FakeHealthChecker([true]),
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        await manager.detectCLIInstall()
        XCTAssertEqual(manager.connectToRunningHost()?.tokenSource, .tokenHome("/tmp/custom-cli-home"))
        XCTAssertEqual(manager.status, .running)
        XCTAssertFalse(manager.managesAgent)
        let stopped = await manager.stop()
        XCTAssertFalse(stopped)
        XCTAssertEqual(launcher.unregisterCount, 0)
        XCTAssertEqual(launcher.registerCount, 0)
        XCTAssertNotNil(manager.lastError)
    }

    func testConnectToRunningHostRefusesWhenHomeWasNotReported() async throws {
        for status in [
            "{\"state\":\"running\",\"exit_code\":null}",
            "{\"state\":\"running\",\"home\":\"relative/home\"}",
        ] {
            let launcher = FakeLaunchAgent()
            let runner = FakeServiceRunner([(0, status)])
            let manager = makeManager(
                launcher: launcher,
                checker: FakeHealthChecker([true]),
                defaults: defaults(),
                serviceRunner: { arguments in await runner.run(arguments) }
            )
            await manager.detectCLIInstall()
            XCTAssertTrue(manager.cliHostRunning)
            XCTAssertNil(manager.connectToRunningHost(), "the app's own token would be rejected")
            XCTAssertTrue(manager.cliHostRunning, "the choice must still be available")
            XCTAssertEqual(manager.status, .stopped)
            XCTAssertEqual(manager.lastError, manager.cliConflictMessage)
            XCTAssertTrue(manager.cliConflictMessage.contains("Upgrade that install"))
            XCTAssertEqual(launcher.registerCount, 0)
        }
    }

    func testStalePollAfterStopDoesNotOverwriteStoppedStatus() async throws {
        let launcher = FakeLaunchAgent()
        let checker = DelayedPollHealthChecker()
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            pollInterval: .seconds(3600)
        )
        await manager.start()
        let polling = await waitUntil(timeout: 1) { checker.pollStarted }
        XCTAssertTrue(polling)
        let stopped = await manager.stop()
        XCTAssertTrue(stopped)
        XCTAssertEqual(manager.status, .stopped)
        XCTAssertEqual(manager.health, .down)
        checker.release()
        try? await Task.sleep(nanoseconds: 30_000_000)
        XCTAssertEqual(manager.status, .stopped, "stale poll must not resurrect a stopped host")
        XCTAssertEqual(manager.health, .down)
    }

    func testStartAfterConnectToRunningHostWhenCLIStopsRegistersBundledAgent() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true, false, true])
        let runner = FakeServiceRunner([
            (0, "{\"state\":\"running\",\"home\":\"/tmp/custom-cli-home\"}"),
            (0, "{\"state\":\"stopped\"}"),
        ])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        await manager.detectCLIInstall()
        XCTAssertEqual(manager.connectToRunningHost()?.tokenSource, .tokenHome("/tmp/custom-cli-home"))
        XCTAssertEqual(manager.status, .running)
        XCTAssertFalse(manager.managesAgent)
        let started = await manager.startUnlessCLIConflict()
        XCTAssertTrue(started)
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        XCTAssertEqual(launcher.registerCount, 1)
        XCTAssertTrue(manager.managesAgent)
        checker.setScript([false])
        await manager.stop()
    }

    func testUseAppHostAfterConnectToRunningHostRegistersBundledAgent() async throws {
        let launcher = FakeLaunchAgent()
        let checker = FakeHealthChecker([true, false, true])
        let runner = FakeServiceRunner([
            (0, "{\"state\":\"running\",\"home\":\"/tmp/custom-cli-home\"}"),
            (0, "not-installed"),
        ])
        let manager = makeManager(
            launcher: launcher,
            checker: checker,
            defaults: defaults(),
            serviceRunner: { arguments in await runner.run(arguments) }
        )
        await manager.detectCLIInstall()
        XCTAssertEqual(manager.connectToRunningHost()?.tokenSource, .tokenHome("/tmp/custom-cli-home"))
        let used = await manager.useAppHost()
        XCTAssertTrue(used)
        let running = await waitUntil { manager.status == .running }
        XCTAssertTrue(running)
        XCTAssertEqual(launcher.registerCount, 1)
        XCTAssertTrue(manager.managesAgent)
        checker.setScript([false])
        await manager.stop()
    }

    func testServiceCommandFindsCLIOutsideMinimalPath() throws {
        let home = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-home-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: home) }
        let bin = home.appendingPathComponent(".local/bin", isDirectory: true)
        try FileManager.default.createDirectory(at: bin, withIntermediateDirectories: true)
        let executable = bin.appendingPathComponent("sevn")
        try Data("#!/bin/sh\n".utf8).write(to: executable)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: executable.path)

        let found = HostManager.serviceCommand(
            arguments: ["service", "status", "--json"],
            environment: ["PATH": "/usr/bin:/bin"],
            homeDirectory: home
        )
        XCTAssertEqual(found.executable.path, executable.path)
        XCTAssertEqual(found.arguments, ["service", "status", "--json"])

        let fallback = HostManager.serviceCommand(
            arguments: ["service", "status"],
            environment: ["PATH": "/usr/bin:/bin"],
            homeDirectory: home,
            isExecutable: { _ in false }
        )
        XCTAssertEqual(fallback.executable.path, "/usr/bin/env")
        XCTAssertEqual(fallback.arguments, ["sevn", "service", "status"])
    }

    func testSystemPermissionCheckerRemembersRequestedPermissions() throws {
        let defaults = defaults()
        var preflight = false
        var trusted = false
        let checker = SystemPermissionChecker(
            defaults: defaults,
            preflightScreenRecording: { preflight },
            requestScreenRecording: { false },
            accessibilityTrusted: { trusted }
        )
        XCTAssertEqual(checker.state().screenRecording, .notDetermined)
        XCTAssertEqual(checker.state().accessibility, .notDetermined)
        checker.request(.screenRecording)
        checker.request(.accessibility)
        XCTAssertEqual(checker.state().screenRecording, .denied)
        XCTAssertEqual(checker.state().accessibility, .denied)
        let reloaded = SystemPermissionChecker(
            defaults: defaults,
            preflightScreenRecording: { preflight },
            requestScreenRecording: { false },
            accessibilityTrusted: { trusted }
        )
        XCTAssertEqual(reloaded.state().screenRecording, .denied)
        XCTAssertEqual(reloaded.state().accessibility, .denied)
        preflight = true
        trusted = true
        XCTAssertEqual(reloaded.state().screenRecording, .granted)
        XCTAssertEqual(reloaded.state().accessibility, .granted)
    }

    func testHotKeyMenuModifiersCoverAllFlags() {
        let config = HotKeyConfig(
            key: "k",
            command: true,
            option: false,
            shift: true,
            control: true
        )
        XCTAssertEqual(config.menuModifiers, [.command, .shift, .control])
        XCTAssertFalse(config.menuModifiers.contains(.option))
    }

    func testHotKeySettingsPersistValidateAndFallback() {
        let store = defaults()
        let model = HotKeySettingsModel(defaults: store)
        XCTAssertEqual(model.config, .quickPrompt)
        XCTAssertNil(model.errorMessage)
        var updates: [HotKeyConfig] = []
        var returnedError: String?
        model.onUpdate = { config in
            updates.append(config)
            return returnedError
        }
        model.key = "8"
        model.command = true
        model.option = true
        model.save()
        XCTAssertEqual(updates.count, 1)
        XCTAssertEqual(updates.first?.key, "8")
        XCTAssertNil(model.errorMessage)
        let loaded = HotKeyConfig.load(from: store)
        XCTAssertEqual(loaded.key, "8")
        XCTAssertEqual(loaded.label, "⌥⌘8")

        model.command = false
        model.option = false
        model.save()
        XCTAssertEqual(updates.count, 1, "invalid shortcut must not be persisted/updated")
        XCTAssertNotNil(model.errorMessage)

        model.option = true
        returnedError = "Shortcut unavailable; using fallback."
        model.save()
        XCTAssertEqual(model.errorMessage, "Shortcut unavailable; using fallback.")

        returnedError = nil
        model.resetToDefault()
        XCTAssertEqual(HotKeyConfig.load(from: store), .quickPrompt)
        XCTAssertNil(model.errorMessage)

        store.set(Data("not-json".utf8), forKey: HotKeyConfig.defaultsKey)
        let corrupted = HotKeySettingsModel(defaults: store)
        XCTAssertEqual(corrupted.config, .quickPrompt)
        XCTAssertNotNil(corrupted.errorMessage)
    }

    func testQuickPromptFallbackCandidatesAreDistinct() {
        let labels = HotKeyConfig.quickPromptFallbacks.map(\.label)
        XCTAssertEqual(labels, ["⌥⌘7", "⌥⌘8", "⌥⌘9"])
        XCTAssertEqual(Set(labels).count, labels.count)
    }

    func testHotKeyConfigRejectsUnsupportedKey() {
        XCTAssertTrue(HotKeyConfig.quickPrompt.isValid)
        let unsupported = HotKeyConfig(
            key: "Z",
            command: true,
            option: false,
            shift: false,
            control: false
        )
        XCTAssertFalse(unsupported.isValid)
        let noModifiers = HotKeyConfig(
            key: "7",
            command: false,
            option: false,
            shift: false,
            control: false
        )
        XCTAssertFalse(noModifiers.isValid)
    }

    func testPermissionFlowDeniedGrantedRevoked() throws {
        try liveTest("tcc-flows: operator clicks in System Settings")
        // Live path (operator): reset only this app's ids, follow the prompts, and
        // check that the guide reflects denied → granted → revoked within 30 s.
        XCTAssertTrue(true)
    }
}
