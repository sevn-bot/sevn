import BackgroundTasks
import Combine
import Foundation
import SevnContracts
import SevnKit
import SevnUI
import SwiftUI
import UIKit
import UserNotifications

/// UIKit background-task bridge for the disconnect grace delay.
public final class IOSBackgroundExecution: BackgroundExecutionProviding, @unchecked Sendable {
    public init() {}

    public func beginBackgroundTask(expiration: @escaping @Sendable () -> Void) async -> Int? {
        await MainActor.run {
            let id = UIApplication.shared.beginBackgroundTask(withName: "sevn.disconnect") {
                expiration()
            }
            return id == .invalid ? nil : id.rawValue
        }
    }

    public func endBackgroundTask(_ id: Int) async {
        await MainActor.run {
            UIApplication.shared.endBackgroundTask(UIBackgroundTaskIdentifier(rawValue: id))
        }
    }
}

public struct AgentDeepLink: Equatable, Sendable {
    public let hostID: String
    public let agentID: String

    public init(hostID: String, agentID: String) {
        self.hostID = hostID
        self.agentID = agentID
    }
}

/// App-side iOS model (plan 0090 D2, D3, D4): profiles, foreground sessions, push tokens.
@MainActor
public final class IOSAppModel: ObservableObject {
    @Published public var profiles: [RemoteHostProfile] = []
    @Published public var activeProfile: RemoteHostProfile?
    @Published public var session: Session?
    @Published public var errorMessage: String?
    @Published public var pairingLink: PairLink?
    @Published public var pendingAgentLink: AgentDeepLink?

    public let profileStore: AppGroupProfileStore
    public let keyStore: DeviceKeyStore
    public let replayStore: PushReplayStore
    @Published public private(set) var apnsToken: String?

    private let connectionFactory:
        @Sendable (RemoteHostProfile, DeviceKeyStore) throws -> any Connection
    private let backgroundExecution: any BackgroundExecutionProviding
    private let backgroundDelay: Duration
    private let injectedLiveActivityController: (any IOSLiveActivityControlling)?

    private var sessions: [String: Session] = [:]
    private var connections: [String: any Connection] = [:]
    private var sessionCancellables: [String: AnyCancellable] = [:]
    private var startTasks: [String: Task<Session?, Never>] = [:]
    private var pendingActivityTokens: [String: String] = [:]

    private lazy var liveActivityController: any IOSLiveActivityControlling = {
        if let injectedLiveActivityController { return injectedLiveActivityController }
        return IOSLiveActivityController { [weak self] deviceID, token in
            guard let self else { throw ConnectionError.closed }
            try await self.registerActivityToken(deviceID: deviceID, token: token)
        }
    }()

    private lazy var lifecycle: RemoteLifecycleManager = RemoteLifecycleManager(
        profilesProvider: { [weak self] in
            await MainActor.run { self?.profiles ?? [] }
        },
        controllerFactory: { [weak self] profile in
            IOSRemoteSessionController(app: self, profile: profile)
        },
        backgroundDelay: backgroundDelay,
        backgroundExecution: backgroundExecution
    )

    public init(
        profileStore: AppGroupProfileStore = AppGroupProfileStore(),
        keyStore: DeviceKeyStore = DeviceKeyStore(),
        replayStore: PushReplayStore = PushReplayStore(),
        connectionFactory: @escaping @Sendable (RemoteHostProfile, DeviceKeyStore) throws ->
            any Connection = { profile, keyStore in
                try RemoteConnectionFactory.makeConnection(profile: profile, keyStore: keyStore)
            },
        backgroundExecution: any BackgroundExecutionProviding = IOSBackgroundExecution(),
        backgroundDelay: Duration = .seconds(30),
        liveActivityController: (any IOSLiveActivityControlling)? = nil
    ) {
        self.profileStore = profileStore
        self.keyStore = keyStore
        self.replayStore = replayStore
        self.connectionFactory = connectionFactory
        self.backgroundExecution = backgroundExecution
        self.backgroundDelay = backgroundDelay
        self.injectedLiveActivityController = liveActivityController
    }

    public func bootstrap() async {
        do {
            _ = try IdentityReconciler.reconcile(profiles: profileStore, keyStore: keyStore)
            let loaded = try profileStore.loadWithIssues()
            profiles = loaded.profiles
            if !loaded.invalid.isEmpty {
                errorMessage = "Skipped \(loaded.invalid.count) invalid host profile(s)."
            }
        } catch {
            errorMessage = error.localizedDescription
            profiles = []
        }
        requestNotificationAuthorization()
        if activeProfile == nil || !profiles.contains(where: { $0.hostID == activeProfile?.hostID }) {
            activeProfile = profiles.first
        }
        await enterForeground()
        if let pending = pendingAgentLink,
           let profile = profiles.first(where: { $0.hostID == pending.hostID }),
           activeProfile?.hostID != profile.hostID || session == nil {
            await openProfile(profile)
        }
    }

    public func requestNotificationAuthorization() {
        // The async API stays on the main actor; the completion-handler variant would inherit
        // main-actor isolation and trap when UIKit calls it on a background queue.
        Task { @MainActor in
            let granted = (try? await UNUserNotificationCenter.current().requestAuthorization(
                options: [.alert, .badge, .sound]
            )) ?? false
            guard granted else { return }
            UIApplication.shared.registerForRemoteNotifications()
        }
    }

    private func registerActivityToken(deviceID: String, token: String) async throws {
        guard let profile = profiles.first(where: { $0.deviceID == deviceID }),
              let connection = connections[profile.hostID] else {
            pendingActivityTokens[deviceID] = token
            throw ConnectionError.notConnected
        }
        do {
            _ = try await PushRegistrar(connection: connection).registerActivityToken(
                deviceID: deviceID,
                activityToken: token
            )
            pendingActivityTokens.removeValue(forKey: deviceID)
        } catch {
            pendingActivityTokens[deviceID] = token
            throw error
        }
    }

    private func flushPendingActivityTokens() async {
        for (deviceID, token) in Array(pendingActivityTokens) {
            do {
                try await registerActivityToken(deviceID: deviceID, token: token)
            } catch {
                // Keep the pending token for the next connected foreground/session.
            }
        }
    }

    private func refreshLiveActivity(for profile: RemoteHostProfile, session: Session) async {
        // A sink task queued just before background suspend must not end the activity.
        guard sessions[profile.hostID] === session else { return }
        guard session.status == .connected else {
            _ = try? await liveActivityController.hostOffline(
                hostID: profile.hostID,
                deviceID: profile.deviceID
            )
            return
        }
        let active = session.agentsByBot.values
            .flatMap { $0 }
            .filter { $0.status == .running || $0.status == .waiting }
        let runningCount = active.count
        let runningBotID = active.first?.bot_id
        let botName = session.bots.first(where: { $0.id == runningBotID })?.name
            ?? session.bots.first?.name
            ?? "sevn"
        let status: String
        if runningCount == 0 {
            status = "idle"
        } else if active.contains(where: { $0.status == .running }) {
            status = "running"
        } else {
            status = "waiting"
        }
        _ = try? await liveActivityController.update(
            hostID: profile.hostID,
            deviceID: profile.deviceID,
            runningCount: runningCount,
            botName: botName,
            status: status
        )
    }

    public func registerAPNsToken(_ data: Data) {
        let token = data.map { String(format: "%02x", $0) }.joined()
        apnsToken = token
        Task { await registerPushTokens() }
    }

    public func registerPushTokens() async {
        guard let token = apnsToken else { return }
        for profile in profiles {
            guard let connection = connections[profile.hostID],
                  let pushKey = try? keyStore.loadPushKey(for: profile.hostID) else { continue }
            let registrar = PushRegistrar(connection: connection)
            _ = try? await registrar.registerAlertToken(
                token,
                x25519PublicKey: pushKey.publicKeyBase64URL
            )
        }
    }

    public func openProfile(_ profile: RemoteHostProfile) async {
        activeProfile = profile
        await lifecycle.resume(profile)
        session = sessions[profile.hostID]
        await flushPendingActivityTokens()
    }

    func resumeSession(for profile: RemoteHostProfile) async {
        await startSession(for: profile)
    }

    func suspendSession(for profile: RemoteHostProfile) async {
        let id = profile.hostID
        let current = sessions.removeValue(forKey: id)
        sessionCancellables.removeValue(forKey: id)
        connections.removeValue(forKey: id)
        if let current {
            await current.stop()
        }
        if activeProfile?.hostID == id || (current.map { session === $0 } ?? false) {
            session = nil
        }
        // Keep the Live Activity alive: the screen is going away but push updates take over.
    }

    func startSession(for profile: RemoteHostProfile) async {
        if let existing = sessions[profile.hostID] {
            if activeProfile?.hostID == profile.hostID {
                session = existing
            }
            return
        }
        if let running = startTasks[profile.hostID] {
            _ = await running.value
            return
        }
        let task = Task { @MainActor [weak self] in
            await self?.createAndStartSession(profile)
        }
        startTasks[profile.hostID] = task
        _ = await task.value
        startTasks.removeValue(forKey: profile.hostID)
    }

    private func createAndStartSession(_ profile: RemoteHostProfile) async -> Session? {
        var created: Session?
        do {
            let directory = profileStore.directory.appendingPathComponent("clients", isDirectory: true)
            let log = try EventLog(directory: directory, hostID: profile.hostID)
            let connection = try connectionFactory(profile, keyStore)
            let session = Session(
                connection: connection,
                eventLog: log,
                hostName: profile.name
            )
            created = session
            sessions[profile.hostID] = session
            connections[profile.hostID] = connection
            sessionCancellables[profile.hostID] = session.objectWillChange
                .sink { [weak self, weak session] _ in
                    Task { @MainActor in
                        guard let self, let session else { return }
                        // objectWillChange fires before the mutation lands; yield once.
                        await Task.yield()
                        await self.refreshLiveActivity(for: profile, session: session)
                    }
                }
            try await session.start()
            await registerPushTokens()
            await flushPendingActivityTokens()
            await refreshLiveActivity(for: profile, session: session)
            if activeProfile?.hostID == profile.hostID {
                self.session = session
            }
            return session
        } catch {
            if let created {
                sessions.removeValue(forKey: profile.hostID)
                connections.removeValue(forKey: profile.hostID)
                sessionCancellables.removeValue(forKey: profile.hostID)
                await created.stop()
                if self.session === created {
                    self.session = nil
                }
            } else {
                sessions.removeValue(forKey: profile.hostID)
                connections.removeValue(forKey: profile.hostID)
                sessionCancellables.removeValue(forKey: profile.hostID)
            }
            errorMessage = error.localizedDescription
            return nil
        }
    }

    /// Foreground: connect to all profiles concurrently; safe when bootstrap and scenePhase
    /// both call it because RemoteLifecycleManager coalesces overlapping runs.
    public func enterForeground() async {
        if activeProfile == nil {
            activeProfile = profiles.first
        }
        await lifecycle.enterForeground()
        if session == nil, let activeProfile {
            session = sessions[activeProfile.hostID]
        }
    }

    /// D3: disconnect 30 seconds after going to the background and rely on push. The shared
    /// lifecycle manager owns the background task and generation guard.
    public func enterBackground() async {
        await lifecycle.enterBackground()
    }

    public func pair(link: PairLink, deviceName: String) async -> RemoteHostProfile? {
        do {
            let pairer = DevicePairer(
                keyStore: keyStore,
                profileStore: profileStore
            )
            let profile = try await pairer.pair(link: link, deviceName: deviceName)
            profiles = try profileStore.load()
            activeProfile = profile
            await openProfile(profile)
            return profile
        } catch {
            errorMessage = error.localizedDescription
            return nil
        }
    }

    public func handleIncomingURL(_ url: URL) {
        guard url.scheme?.lowercased() == "sevn" else { return }
        if let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
           components.host?.lowercased() == "pair" {
            do {
                pairingLink = try PairLink.parse(url.absoluteString)
            } catch {
                pairingLink = nil
                errorMessage = error.localizedDescription
            }
        }
    }

    public func takePairingLink() -> PairLink? {
        defer { pairingLink = nil }
        return pairingLink
    }

    public func openAgentNotification(hostID: String, agentID: String) {
        let link = AgentDeepLink(hostID: hostID, agentID: agentID)
        pendingAgentLink = link
        if let profile = profiles.first(where: { $0.hostID == hostID }) {
            Task { @MainActor [weak self] in
                await self?.openProfile(profile)
            }
        }
    }

    public func finishAgentNotification(agentID: String) {
        if pendingAgentLink?.agentID == agentID {
            pendingAgentLink = nil
        }
    }

    // MARK: - Background refresh (D3)

    public func scheduleBackgroundRefresh() {
        let request = BGAppRefreshTaskRequest(identifier: BackgroundRefreshRunner.identifier)
        request.earliestBeginDate = Date().addingTimeInterval(15 * 60)
        try? BGTaskScheduler.shared.submit(request)
    }

    /// Apply a short `sync.since` refresh to the durable EventLog through Session's own
    /// snapshot/event path. Works on a background launch even when no profile is active.
    @discardableResult
    public func performBackgroundRefreshNow() async -> Bool {
        if profiles.isEmpty {
            do {
                let loaded = try profileStore.loadWithIssues()
                profiles = loaded.profiles
            } catch {
                return false
            }
        }
        if activeProfile == nil {
            activeProfile = profiles.first
        }
        guard let profile = activeProfile ?? profiles.first else { return false }
        do {
            let directory = profileStore.directory.appendingPathComponent("clients", isDirectory: true)
            let log = try EventLog(directory: directory, hostID: profile.hostID)
            let connection = try connectionFactory(profile, keyStore)
            let session = Session(connection: connection, eventLog: log, hostName: profile.name)
            do {
                try await session.start()
            } catch {
                try? await connection.close()
                throw error
            }
            await session.stop()
            return true
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    func performBackgroundRefresh(_ task: BGAppRefreshTask) async {
        scheduleBackgroundRefresh()
        let work = Task { @MainActor [weak self] () -> Bool in
            guard let self else { return false }
            return await self.performBackgroundRefreshNow()
        }
        task.expirationHandler = { work.cancel() }
        let ok = await work.value
        task.setTaskCompleted(success: ok)
    }
}

/// Bridges the shared lifecycle manager to IOSAppModel without duplicating lifecycle state.
private final class IOSRemoteSessionController: RemoteSessionController, @unchecked Sendable {
    private weak var app: IOSAppModel?
    private let profile: RemoteHostProfile

    init(app: IOSAppModel?, profile: RemoteHostProfile) {
        self.app = app
        self.profile = profile
    }

    func resume() async throws {
        guard let app else { return }
        await app.resumeSession(for: profile)
    }

    func suspend() async {
        guard let app else { return }
        await app.suspendSession(for: profile)
    }
}
