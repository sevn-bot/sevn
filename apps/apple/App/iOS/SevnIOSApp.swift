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

/// User-visible connection state for the active chat. Offline keeps the stored messages
/// visible with a Retry action instead of blanking the screen.
public enum IOSSessionConnectionPhase: Equatable, Sendable {
    case idle
    case connecting
    case online
    case offline(String)
}

public typealias IOSPairingHandler = @Sendable (PairLink, String) async throws -> RemoteHostProfile

/// App-side iOS model (plan 0090 D2, D3, D4): profiles, foreground sessions, push tokens.
@MainActor
public final class IOSAppModel: ObservableObject {
    @Published public var profiles: [RemoteHostProfile] = []
    @Published public var activeProfile: RemoteHostProfile?
    @Published public private(set) var session: Session?
    @Published public private(set) var sessionHostID: String?
    @Published public var errorMessage: String?
    @Published public var pairingLink: PairLink?
    @Published public var pendingAgentLink: AgentDeepLink?
    @Published public var connectionPhase: IOSSessionConnectionPhase = .idle

    public let profileStore: AppGroupProfileStore
    public let keyStore: DeviceKeyStore
    public let replayStore: PushReplayStore
    @Published public private(set) var apnsToken: String?

    private let connectionFactory:
        @Sendable (RemoteHostProfile, DeviceKeyStore) throws -> any Connection
    private let backgroundExecution: any BackgroundExecutionProviding
    private let backgroundDelay: Duration
    private let injectedLiveActivityController: (any IOSLiveActivityControlling)?
    private let pairing: IOSPairingHandler

    private var sessions: [String: Session] = [:]
    private var connections: [String: any Connection] = [:]
    private var sessionCancellables: [String: AnyCancellable] = [:]
    private var startTasks: [String: Task<Void, Never>] = [:]
    private(set) var pendingActivityTokens: [String: String] = [:]
    private var suspendedHosts: Set<String> = []
    private var startingHosts: Set<String> = []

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
        liveActivityController: (any IOSLiveActivityControlling)? = nil,
        pairing: IOSPairingHandler? = nil
    ) {
        self.profileStore = profileStore
        self.keyStore = keyStore
        self.replayStore = replayStore
        self.connectionFactory = connectionFactory
        self.backgroundExecution = backgroundExecution
        self.backgroundDelay = backgroundDelay
        self.injectedLiveActivityController = liveActivityController
        let store = profileStore
        let keys = keyStore
        self.pairing = pairing ?? { link, deviceName in
            try await DevicePairer(keyStore: keys, profileStore: store)
                .pair(link: link, deviceName: deviceName)
        }
    }

    private func showSession(_ newSession: Session?, for hostID: String) {
        session = newSession
        sessionHostID = newSession == nil ? nil : hostID
    }

    /// The visible session for a host, never another host's session.
    public func session(for hostID: String) -> Session? {
        guard activeProfile?.hostID == hostID, sessionHostID == hostID else { return nil }
        return session
    }

    public func bootstrap() async {
        await liveActivityController.adoptActiveActivities()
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
        // Ask only after a host is paired; a first-launch permission alert must not cover
        // the pairing sheet or its Confirm button.
        if !profiles.isEmpty {
            requestNotificationAuthorization()
        }
        if activeProfile == nil || !profiles.contains(where: { $0.hostID == activeProfile?.hostID }) {
            activeProfile = profiles.first
        }
        await enterForeground()
        if let pending = pendingAgentLink,
           let profile = profiles.first(where: { $0.hostID == pending.hostID }),
           activeProfile?.hostID != profile.hostID || session(for: profile.hostID) == nil {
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

    func registerActivityToken(deviceID: String, token: String) async throws {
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
        guard sessions[profile.hostID] === session,
              !suspendedHosts.contains(profile.hostID),
              !startingHosts.contains(profile.hostID) else { return }
        switch session.status {
        case .connected:
            break
        case .idle, .connecting, .reconnecting:
            // A relaunch or foreground return while the host is only connecting must not
            // end the adopted Live Activity; wait for the connection to settle.
            return
        case .closed, .unauthorized, .incompatible, .configuration:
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
        // Never leave the previous host's chat on screen while the new host has no session.
        showSession(sessions[profile.hostID], for: profile.hostID)
        await lifecycle.resume(profile)
        guard activeProfile?.hostID == profile.hostID else { return }
        showSession(sessions[profile.hostID], for: profile.hostID)
        await flushPendingActivityTokens()
    }

    public func retryActiveProfile() async {
        guard let profile = activeProfile ?? profiles.first else { return }
        await startSession(for: profile)
    }

    func resumeSession(for profile: RemoteHostProfile) async {
        await startSession(for: profile)
    }

    func suspendSession(for profile: RemoteHostProfile) async {
        let id = profile.hostID
        suspendedHosts.insert(id)
        // Keep the Session, its EventLog-backed messages and the connection object so the
        // open chat keeps its identity and draft; only the transport is disconnected.
        if let current = sessions[id] {
            await current.stop()
        }
        if activeProfile?.hostID == id {
            showSession(sessions[id], for: id)
            connectionPhase = .idle
        }
        // Keep the Live Activity alive: the screen is going away but push updates take over.
    }

    func startSession(for profile: RemoteHostProfile) async {
        if let existing = sessions[profile.hostID] {
            if activeProfile?.hostID == profile.hostID {
                showSession(existing, for: profile.hostID)
            }
            switch existing.status {
            case .connected:
                if activeProfile?.hostID == profile.hostID {
                    connectionPhase = .online
                }
                return
            case .connecting, .reconnecting:
                if activeProfile?.hostID == profile.hostID {
                    connectionPhase = .connecting
                }
                return
            default:
                break
            }
        }
        if let running = startTasks[profile.hostID] {
            _ = await running.value
            return
        }
        let target: Session
        if let existing = sessions[profile.hostID] {
            target = existing
        } else {
            do {
                target = try makeSession(for: profile)
            } catch {
                errorMessage = error.localizedDescription
                if activeProfile?.hostID == profile.hostID {
                    showSession(nil, for: profile.hostID)
                    connectionPhase = .offline(error.localizedDescription)
                }
                return
            }
        }
        suspendedHosts.remove(profile.hostID)
        startingHosts.insert(profile.hostID)
        if activeProfile?.hostID == profile.hostID {
            showSession(target, for: profile.hostID)
            connectionPhase = .connecting
        }
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.startExistingSession(target, profile: profile)
        }
        startTasks[profile.hostID] = task
        _ = await task.value
        guard sessions[profile.hostID] === target else { return }
        startTasks.removeValue(forKey: profile.hostID)
        startingHosts.remove(profile.hostID)
    }

    private func makeSession(for profile: RemoteHostProfile) throws -> Session {
        let directory = profileStore.directory.appendingPathComponent("clients", isDirectory: true)
        let log = try EventLog(directory: directory, hostID: profile.hostID)
        let connection = try connectionFactory(profile, keyStore)
        let session = Session(
            connection: connection,
            eventLog: log,
            hostName: profile.name
        )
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
        return session
    }

    private func startExistingSession(_ session: Session, profile: RemoteHostProfile) async {
        do {
            try await session.start()
            guard sessions[profile.hostID] === session else {
                await session.stop()
                return
            }
            // Status updates during connect happen before the first snapshot is applied;
            // only refresh the Live Activity once the session has synced.
            startingHosts.remove(profile.hostID)
            await registerPushTokens()
            await flushPendingActivityTokens()
            guard sessions[profile.hostID] === session else { return }
            await refreshLiveActivity(for: profile, session: session)
            if activeProfile?.hostID == profile.hostID, sessions[profile.hostID] === session {
                showSession(session, for: profile.hostID)
                connectionPhase = .online
            }
        } catch {
            // Keep the offline Session and its stored messages; a Retry reuses this same
            // object so the open ChatModel keeps its draft.
            await session.stop()
            guard sessions[profile.hostID] === session else { return }
            startingHosts.remove(profile.hostID)
            if activeProfile?.hostID == profile.hostID {
                showSession(session, for: profile.hostID)
                connectionPhase = .offline(error.localizedDescription)
            }
            errorMessage = error.localizedDescription
        }
    }

    /// Foreground: connect to all profiles concurrently; safe when bootstrap and scenePhase
    /// both call it because RemoteLifecycleManager coalesces overlapping runs.
    public func enterForeground() async {
        if activeProfile == nil {
            activeProfile = profiles.first
        }
        await lifecycle.enterForeground()
        if let activeProfile {
            showSession(sessions[activeProfile.hostID], for: activeProfile.hostID)
        }
    }

    /// D3: disconnect 30 seconds after going to the background and rely on push. The shared
    /// lifecycle manager owns the background task and generation guard.
    public func enterBackground() async {
        await lifecycle.enterBackground()
    }

    private func tearDownHost(hostID: String, oldDeviceID: String?) async {
        // Drop the cached controller before the first await. Otherwise a foreground
        // transition during teardown can resume the old profile through the stale controller.
        await lifecycle.forget(hostID: hostID)
        let oldSession = sessions.removeValue(forKey: hostID)
        let oldConnection = connections.removeValue(forKey: hostID)
        sessionCancellables.removeValue(forKey: hostID)?.cancel()
        startTasks.removeValue(forKey: hostID)?.cancel()
        startingHosts.remove(hostID)
        suspendedHosts.remove(hostID)
        if let oldDeviceID {
            pendingActivityTokens.removeValue(forKey: oldDeviceID)
        }
        if sessionHostID == hostID {
            showSession(nil, for: hostID)
        }
        await liveActivityController.forgetHost(hostID: hostID)
        if let oldSession {
            await oldSession.stop()
        } else if let oldConnection {
            await oldConnection.close()
        }
    }

    public func pair(link: PairLink, deviceName: String) async -> RemoteHostProfile? {
        do {
            let previous = profiles.first(where: { $0.hostID == link.hostID })
            let profile = try await pairing(link, deviceName)
            profiles = try profileStore.load()
            if previous != nil || sessions[profile.hostID] != nil || connections[profile.hostID] != nil {
                await tearDownHost(hostID: profile.hostID, oldDeviceID: previous?.deviceID)
            }
            activeProfile = profile
            await openProfile(profile)
            requestNotificationAuthorization()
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

    public func clearPendingAgentLink() {
        pendingAgentLink = nil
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
