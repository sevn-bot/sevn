import BackgroundTasks
import Combine
import Foundation
import SevnContracts
import SevnKit
import SevnUI
import SwiftUI
import UIKit
import UserNotifications

/// App-side iOS model (plan 0090 D2, D3, D4): profiles, foreground sessions, push tokens.
@MainActor
public final class IOSAppModel: ObservableObject {
    @Published public var profiles: [RemoteHostProfile] = []
    @Published public var activeProfile: RemoteHostProfile?
    @Published public var session: Session?
    @Published public var errorMessage: String?
    @Published public var pairingLink: PairLink?
    @Published public var pendingAgentLink: (hostID: String, agentID: String)?

    public let profileStore: AppGroupProfileStore
    public let keyStore: DeviceKeyStore
    public let replayStore: PushReplayStore
    @Published public private(set) var apnsToken: String?

    private var sessions: [String: Session] = [:]
    private var connections: [String: any Connection] = [:]
    private var sessionCancellables: [String: AnyCancellable] = [:]
    private var backgroundTask: Task<Void, Never>?
    private var pendingPushOpen: (hostID: String, agentID: String)?

    private lazy var liveActivityController = IOSLiveActivityController { [weak self] deviceID, token in
        guard let self else { return }
        await self.registerActivityToken(deviceID: deviceID, token: token)
    }

    public init(
        profileStore: AppGroupProfileStore = AppGroupProfileStore(),
        keyStore: DeviceKeyStore = DeviceKeyStore(),
        replayStore: PushReplayStore = PushReplayStore()
    ) {
        self.profileStore = profileStore
        self.keyStore = keyStore
        self.replayStore = replayStore
        registerBackgroundTask()
    }

    public func bootstrap() async {
        do {
            _ = try IdentityReconciler.reconcile(profiles: profileStore, keyStore: keyStore)
            profiles = try profileStore.load()
        } catch {
            errorMessage = error.localizedDescription
            profiles = []
        }
        requestNotificationAuthorization()
        if activeProfile == nil {
            activeProfile = profiles.first
        }
        await enterForeground()
    }

    public func requestNotificationAuthorization() {
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .badge, .sound]) { granted, _ in
            guard granted else { return }
            DispatchQueue.main.async {
                UIApplication.shared.registerForRemoteNotifications()
            }
        }
    }

    private func registerActivityToken(deviceID: String, token: String) async {
        guard let profile = profiles.first(where: { $0.deviceID == deviceID }),
              let connection = connections[profile.hostID] else { return }
        _ = try? await PushRegistrar(connection: connection).registerActivityToken(
            deviceID: deviceID,
            activityToken: token
        )
    }

    private func refreshLiveActivity(for profile: RemoteHostProfile, session: Session) async {
        let running = session.agentsByBot.values
            .flatMap { $0 }
            .filter { $0.status == .running }
        let runningCount = running.count
        let runningBotID = running.first?.bot_id
        let botName = session.bots.first(where: { $0.id == runningBotID })?.name
            ?? session.bots.first?.name
            ?? "sevn"
        let status = runningCount > 0 ? "running" : "idle"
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
            guard let connection = connections[profile.hostID] else { continue }
            guard let pushKey = try? keyStore.pushKey(for: profile.hostID) else { continue }
            let registrar = PushRegistrar(connection: connection)
            _ = try? await registrar.registerAlertToken(
                token,
                x25519PublicKey: pushKey.publicKeyBase64URL
            )
        }
    }

    public func openProfile(_ profile: RemoteHostProfile) async {
        activeProfile = profile
        await startSession(for: profile)
        session = sessions[profile.hostID]
    }

    private func startSession(for profile: RemoteHostProfile) async {
        if sessions[profile.hostID] != nil {
            session = sessions[profile.hostID]
            return
        }
        do {
            let directory = profileStore.directory.appendingPathComponent("clients", isDirectory: true)
            let log = try EventLog(directory: directory, hostID: profile.hostID)
            let connection = try RemoteConnectionFactory.makeConnection(
                profile: profile,
                keyStore: keyStore
            )
            let created = Session(
                connection: connection,
                eventLog: log,
                hostName: profile.name
            )
            sessions[profile.hostID] = created
            connections[profile.hostID] = connection
            sessionCancellables[profile.hostID] = created.objectWillChange
                .sink { [weak self, weak created] _ in
                    Task { @MainActor in
                        guard let self, let created else { return }
                        // objectWillChange fires before the mutation lands; yield once.
                        await Task.yield()
                        await self.refreshLiveActivity(for: profile, session: created)
                    }
                }
            try await created.start()
            await registerPushTokens()
            await refreshLiveActivity(for: profile, session: created)
            if let activeProfile, activeProfile.hostID == profile.hostID {
                session = created
            }
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    public func enterForeground() async {
        backgroundTask?.cancel()
        backgroundTask = nil
        for profile in profiles {
            await startSession(for: profile)
        }
    }

    /// D3: disconnect 30 seconds after going to the background and rely on push.
    public func enterBackground() {
        backgroundTask?.cancel()
        backgroundTask = Task { @MainActor [weak self] in
            do {
                try await Task.sleep(for: .seconds(30))
            } catch {
                return
            }
            await self?.disconnectAll()
        }
    }

    private func disconnectAll() async {
        for id in Array(sessions.keys) {
            if let profile = profiles.first(where: { $0.hostID == id }) {
                _ = try? await liveActivityController.hostOffline(
                    hostID: profile.hostID,
                    deviceID: profile.deviceID
                )
            }
            if let current = sessions[id] {
                await current.stop()
            }
            await connections[id]?.close()
        }
        sessionCancellables.removeAll()
        sessions.removeAll()
        connections.removeAll()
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
                errorMessage = error.localizedDescription
            }
        }
    }

    public func openAgentNotification(hostID: String, agentID: String) {
        pendingAgentLink = (hostID, agentID)
        if let profile = profiles.first(where: { $0.hostID == hostID }) {
            Task { await openProfile(profile) }
        }
    }

    public func handleNotificationTap(userInfo: [AnyHashable: Any]) {
        let presentation = NotificationContentBuilder.prepare(
            userInfo: userInfo,
            keyStore: keyStore,
            profileStore: profileStore,
            replayStore: replayStore
        )
        guard !presentation.isFallback,
              let hostID = presentation.hostID,
              let agentID = presentation.agentID else {
            return
        }
        pendingAgentLink = (hostID, agentID)
        pendingPushOpen = (hostID, agentID)
        if let profile = profiles.first(where: { $0.hostID == hostID }) {
            Task { await openProfile(profile) }
        }
    }

    // MARK: - Background refresh (D3)

    private func registerBackgroundTask() {
        BGTaskScheduler.shared.register(
            forTaskWithIdentifier: BackgroundRefreshRunner.identifier,
            using: nil
        ) { [weak self] task in
            guard let appTask = task as? BGAppRefreshTask else {
                task.setTaskCompleted(success: false)
                return
            }
            Task { @MainActor in
                await self?.performBackgroundRefresh(appTask)
            }
        }
    }

    public func scheduleBackgroundRefresh() {
        let request = BGAppRefreshTaskRequest(identifier: BackgroundRefreshRunner.identifier)
        request.earliestBeginDate = Date().addingTimeInterval(15 * 60)
        try? BGTaskScheduler.shared.submit(request)
    }

    private func performBackgroundRefresh(_ task: BGAppRefreshTask) async {
        scheduleBackgroundRefresh()
        let work = Task { @MainActor [weak self] () -> Bool in
            guard let self, let profile = self.activeProfile else { return false }
            do {
                let directory = self.profileStore.directory
                    .appendingPathComponent("clients", isDirectory: true)
                let log = try EventLog(directory: directory, hostID: profile.hostID)
                let seq = try log.lastSeq()
                let runner = BackgroundRefreshRunner { profile, lastSeq in
                    let connection = try RemoteConnectionFactory.makeConnection(
                        profile: profile,
                        keyStore: self.keyStore
                    )
                    try await connection.connect()
                    defer { Task { await connection.close() } }
                    let calls = Calls(connection: connection)
                    let page = try await calls.syncSince(seq: lastSeq)
                    return page.next_seq
                }
                return try await runner.run(
                    profiles: self.profiles,
                    activeHostID: profile.hostID,
                    lastSeq: seq
                )
            } catch {
                return false
            }
        }
        task.expirationHandler = { work.cancel() }
        let ok = await work.value
        task.setTaskCompleted(success: ok)
    }
}
