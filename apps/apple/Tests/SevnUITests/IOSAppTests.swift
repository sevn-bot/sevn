import Foundation
import SevnContracts
import SevnKit
import SwiftUI
@testable import SevnUI
@testable import Sevn
import UIKit
import ViewInspector
import XCTest

private final class LockedBox<Value>: @unchecked Sendable {
    private let lock = NSLock()
    private var value: Value

    init(_ value: Value) { self.value = value }

    func withLock<Result>(_ body: (inout Value) -> Result) -> Result {
        lock.lock()
        defer { lock.unlock() }
        return body(&value)
    }
}

private final class RecordingBackgroundExecution: BackgroundExecutionProviding, @unchecked Sendable {
    private let lock = NSLock()
    private var nextID = 0
    private var beganCount = 0
    private var endedIDs: [Int] = []
    private var storedExpiration: (@Sendable () -> Void)?

    var began: Int { lock.withLock { beganCount } }
    var ended: [Int] { lock.withLock { endedIDs } }
    var expiration: (@Sendable () -> Void)? { lock.withLock { storedExpiration } }

    func beginBackgroundTask(expiration: @escaping @Sendable () -> Void) async -> Int? {
        lock.withLock {
            nextID += 1
            beganCount += 1
            storedExpiration = expiration
            return nextID
        }
    }

    func endBackgroundTask(_ id: Int) async {
        lock.withLock { endedIDs.append(id) }
    }
}

@MainActor
private final class RecordingLiveActivity: IOSLiveActivityControlling {
    var updates = 0
    var hostOfflineCount = 0
    private(set) var activityCalls: [String] = []

    func update(
        hostID: String,
        deviceID: String,
        runningCount: Int,
        botName: String,
        status: String
    ) async throws -> LiveActivityTransition? {
        updates += 1
        activityCalls.append("\(status):\(runningCount)")
        return nil
    }

    func hostOffline(hostID: String, deviceID: String) async throws -> LiveActivityTransition? {
        hostOfflineCount += 1
        activityCalls.append("offline:0")
        return nil
    }
}

@MainActor
private func waitForCondition(
    timeout: TimeInterval = 3,
    _ condition: @MainActor () async -> Bool
) async -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        if await condition() { return true }
        try? await Task.sleep(for: .milliseconds(10))
    }
    return await condition()
}

private final class ProfileFixture {
    let directory: URL
    let store: AppGroupProfileStore
    let keychain: MemoryKeychain
    let keyStore: DeviceKeyStore

    init() throws {
        directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-ios-app-\(UUID().uuidString)", isDirectory: true)
        store = AppGroupProfileStore(directory: directory)
        keychain = MemoryKeychain()
        keyStore = DeviceKeyStore(
            service: "bot.sevn.tests.iosapp.\(UUID().uuidString)",
            accessGroup: nil,
            keychain: keychain
        )
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    }

    func profile(hostID: String = "host_1", deviceID: String = "dev_1") throws -> RemoteHostProfile {
        let key = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: hostID,
            name: "Test Host",
            hostPubkey: key.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: key.rawPublicKey),
            deviceID: deviceID,
            scope: .member,
            directURL: "wss://host.example/ws"
        )
        try store.upsert(profile)
        return profile
    }

    func cleanup() {
        try? FileManager.default.removeItem(at: directory)
    }
}

@MainActor
final class IOSAppTests: XCTestCase {
    func testFailedStartIsRemovedAndBackgroundDisconnectDoesNotEndActivity() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let profile = try fixture.profile()
        let first = FakeConnection(handler: snapshotHandler())
        await first.failNextConnect(ConnectionError.transport("offline"))
        let second = FakeConnection(handler: snapshotHandler())
        let connections = LockedBox([first, second])
        let liveActivity = RecordingLiveActivity()
        let background = RecordingBackgroundExecution()
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { _, _ in
                connections.withLock { list in list.removeFirst() }
            },
            backgroundExecution: background,
            backgroundDelay: .milliseconds(40),
            liveActivityController: liveActivity
        )
        app.profiles = [profile]
        app.activeProfile = profile
        await app.openProfile(profile)
        XCTAssertNotNil(app.session, "a failed first start keeps the offline chat session")
        if case .offline = app.connectionPhase {
            // expected offline state with stored history
        } else {
            XCTFail("expected offline phase after a failed first start")
        }
        await app.openProfile(profile)
        XCTAssertNotNil(app.session, "the host can retry the same offline session")
        XCTAssertEqual(app.connectionPhase, .online)
        let offlineCallsBeforeBackground = liveActivity.hostOfflineCount
        await app.enterBackground()
        XCTAssertEqual(background.began, 1, "the 30s delay needs a background task")
        try? await Task.sleep(for: .milliseconds(120))
        XCTAssertNotNil(app.session, "background disconnect keeps the offline chat session")
        XCTAssertEqual(
            liveActivity.hostOfflineCount,
            offlineCallsBeforeBackground,
            "background disconnect keeps the activity for push"
        )
        XCTAssertFalse(background.ended.isEmpty)
    }

    func testForegroundConnectsHostsConcurrentlyAndCoalesces() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let hostA = try fixture.profile(hostID: "host_a")
        let hostB = try fixture.profile(hostID: "host_b")
        let a = FakeConnection(handler: snapshotHandler())
        let b = FakeConnection(handler: snapshotHandler())
        await a.blockConnect()
        await b.blockConnect()
        let byID = LockedBox(["host_a": a, "host_b": b])
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { profile, _ in byID.withLock { $0[profile.hostID]! } },
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: RecordingLiveActivity()
        )
        app.profiles = [hostA, hostB]
        async let first: Void = app.enterForeground()
        async let second: Void = app.enterForeground()
        let deadline = Date().addingTimeInterval(2)
        while Date() < deadline {
            let opsA = await a.operations
            let opsB = await b.operations
            if opsA.contains("connect:0") && opsB.contains("connect:0") { break }
            try? await Task.sleep(for: .milliseconds(10))
        }
        let opsA = await a.operations
        let opsB = await b.operations
        let bothStarted = opsA.contains("connect:0") && opsB.contains("connect:0")
        XCTAssertTrue(bothStarted, "both hosts must connect concurrently")
        await a.releaseConnect()
        await b.releaseConnect()
        _ = await (first, second)
        let countA = await a.connectCount
        let countB = await b.connectCount
        XCTAssertEqual(countA, 1)
        XCTAssertEqual(countB, 1)
        // A later foreground transition supersedes a pending background disconnect.
        await app.enterBackground()
        try? await Task.sleep(for: .milliseconds(20))
        await app.enterForeground()
        try? await Task.sleep(for: .milliseconds(80))
        XCTAssertNotNil(app.session, "returning to foreground must cancel the pending disconnect")
    }

    func testBackgroundRefreshLoadsProfilesAndAppliesSyncToEventLog() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let profile = try fixture.profile()
        let box = LockedBox<FakeConnection?>(nil)
        let connection = FakeConnection()
        box.withLock { $0 = connection }
        let snapshot = snapshotHandler()
        await connection.setHandler { method, params in
            if method == "sync.since" {
                let seq = params["seq"]?.intValue ?? 0
                if seq == 0, let conn = box.withLock({ $0 }) {
                    Task {
                        await conn.emitEvent(seq: 1, kind: "system.ping", data: ["seq": .int(1)])
                    }
                }
                return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
            }
            return try await snapshot(method, params)
        }
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { _, _ in box.withLock { $0! } },
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: RecordingLiveActivity()
        )
        // Background launch: profiles were not loaded because no view body ran.
        XCTAssertTrue(app.profiles.isEmpty)
        let ok = await app.performBackgroundRefreshNow()
        XCTAssertTrue(ok)
        XCTAssertEqual(app.profiles.map(\.hostID), [profile.hostID])
        XCTAssertEqual(app.activeProfile?.hostID, profile.hostID)
        let log = try EventLog(
            directory: fixture.store.directory.appendingPathComponent("clients", isDirectory: true),
            hostID: profile.hostID
        )
        XCTAssertEqual(try log.lastSeq(), 1)
        XCTAssertEqual(try log.events().map(\.seq), [1])
    }

    func testLiveActivityCountsWaitingAgentsAndEndsWhenHostDisconnects() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let profile = try fixture.profile()
        let connection = FakeConnection(handler: snapshotHandler(
            bots: [sampleBot()],
            agents: [sampleAgent(status: .waiting)]
        ))
        let liveActivity = RecordingLiveActivity()
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { _, _ in connection },
            backgroundExecution: RecordingBackgroundExecution(),
            backgroundDelay: .milliseconds(10),
            liveActivityController: liveActivity
        )
        app.profiles = [profile]
        app.activeProfile = profile
        await app.openProfile(profile)
        XCTAssertNotNil(app.session)
        XCTAssertTrue(
            liveActivity.activityCalls.contains("waiting:1"),
            "\(liveActivity.activityCalls)"
        )
        await connection.emitStatus(.reconnecting)
        try? await Task.sleep(for: .milliseconds(120))
        XCTAssertEqual(
            liveActivity.hostOfflineCount,
            0,
            "reconnecting must not end the Live Activity"
        )
        await connection.emitStatus(.closed)
        let deadline = Date().addingTimeInterval(2)
        while Date() < deadline, liveActivity.hostOfflineCount == 0 {
            try? await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertGreaterThanOrEqual(liveActivity.hostOfflineCount, 1)
        XCTAssertTrue(liveActivity.activityCalls.contains("offline:0"))
        await app.enterBackground()
        try? await Task.sleep(for: .milliseconds(40))
    }

    func testAdoptedActivitySurvivesConnectingAndReconnecting() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let profile = try fixture.profile()
        let connection = FakeConnection(handler: snapshotHandler(
            bots: [sampleBot()],
            agents: [sampleAgent(status: .running)]
        ))
        await connection.blockConnect()
        let state = LiveActivityState(runningCount: 1, botName: "Alpha", status: "running")
        let handle = FakeLiveActivityHandle(
            hostID: profile.hostID,
            deviceID: profile.deviceID,
            state: state,
            tokens: []
        )
        let provider = FakeLiveActivityProvider(active: [handle])
        let controller = IOSLiveActivityController(provider: provider) { _, _ in }
        await controller.adoptActiveActivities()
        XCTAssertFalse(handle.ended)
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { _, _ in connection },
            backgroundExecution: RecordingBackgroundExecution(),
            backgroundDelay: .milliseconds(10),
            liveActivityController: controller
        )
        app.profiles = [profile]
        app.activeProfile = profile
        let open = Task { await app.openProfile(profile) }
        let deadline = Date().addingTimeInterval(2)
        while Date() < deadline, !(await connection.operations.contains("connect:0")) {
            try? await Task.sleep(for: .milliseconds(10))
        }
        await connection.emitStatus(.connecting)
        try? await Task.sleep(for: .milliseconds(80))
        XCTAssertFalse(handle.ended, "connecting must not end an adopted activity")
        await connection.releaseConnect()
        await open.value
        XCTAssertFalse(handle.ended, "a failed update must not end the adopted activity")
        await connection.emitStatus(.reconnecting)
        try? await Task.sleep(for: .milliseconds(120))
        XCTAssertFalse(handle.ended, "reconnecting must not end an adopted activity")
        XCTAssertTrue(provider.requested.isEmpty, "adoption must not start a second activity")
        await app.enterBackground()
        try? await Task.sleep(for: .milliseconds(30))
    }

    func testRealOfflineStateEndsAdoptedActivity() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let profile = try fixture.profile()
        let connection = FakeConnection(handler: snapshotHandler(
            bots: [sampleBot()],
            agents: [sampleAgent(status: .running)]
        ))
        let state = LiveActivityState(runningCount: 1, botName: "Alpha", status: "running")
        let handle = FakeLiveActivityHandle(
            hostID: profile.hostID,
            deviceID: profile.deviceID,
            state: state,
            tokens: []
        )
        let provider = FakeLiveActivityProvider(active: [handle])
        let controller = IOSLiveActivityController(provider: provider) { _, _ in }
        await controller.adoptActiveActivities()
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { _, _ in connection },
            backgroundExecution: RecordingBackgroundExecution(),
            backgroundDelay: .milliseconds(10),
            liveActivityController: controller
        )
        app.profiles = [profile]
        app.activeProfile = profile
        await app.openProfile(profile)
        XCTAssertFalse(handle.ended)
        await connection.emitStatus(.closed)
        let deadline = Date().addingTimeInterval(2)
        while Date() < deadline, !handle.ended {
            try? await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertTrue(handle.ended, "a real offline state must end the adopted activity")
        await app.enterBackground()
        try? await Task.sleep(for: .milliseconds(30))
    }

    func testPushRegistrationDoesNotCreateMissingPushKeyForPairedHost() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let profile = try fixture.profile()
        let connection = FakeConnection(handler: snapshotHandler())
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { _, _ in connection },
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: RecordingLiveActivity()
        )
        app.profiles = [profile]
        app.activeProfile = profile
        await app.openProfile(profile)
        XCTAssertNotNil(app.session)
        let signing = try fixture.keyStore.signingKey(for: profile.hostID)
        XCTAssertEqual(signing.rawPublicKey.count, 32)
        await app.registerPushTokens()
        XCTAssertNil(try fixture.keyStore.loadPushKey(for: profile.hostID))
        XCTAssertFalse(
            fixture.keychain.hasItem(service: fixture.keyStore.service, account: "x25519.\(profile.hostID)")
        )
        let requests = await connection.requests.map(\.method)
        XCTAssertFalse(requests.contains("push.register"))
    }

    func testPairingLinkIsPrefilledAndConsumed() throws {
        let link = try PairLink.parse(
            "sevn://pair?h=host_abc&k=fp&t=ticket-1&d=wss%3A%2F%2Fhost.example%2Fws"
        )
        let model = PairingModel()
        model.prefill(link)
        XCTAssertEqual(model.candidate, link)
        XCTAssertTrue(model.rawLink.contains("sevn://pair?"))
        let app = IOSAppModel(
            profileStore: AppGroupProfileStore(directory: FileManager.default.temporaryDirectory
                .appendingPathComponent("sevn-pairing-\(UUID().uuidString)", isDirectory: true)),
            keyStore: DeviceKeyStore(
                service: "bot.sevn.tests.pair.\(UUID().uuidString)",
                accessGroup: nil,
                keychain: MemoryKeychain()
            ),
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: RecordingLiveActivity()
        )
        app.handleIncomingURL(URL(string: link.rawLinkString)!)
        XCTAssertNotNil(app.pairingLink)
        XCTAssertEqual(app.takePairingLink(), link)
        XCTAssertNil(app.pairingLink, "a prefilled pairing link must be cleared after use")
    }

    func testAppDelegateRegistersBackgroundRefresh() {
        let delegate = IOSPushDelegate()
        var registeredIdentifier: String?
        delegate.backgroundTaskRegistrar = { identifier, _ in
            registeredIdentifier = identifier
            return true
        }
        XCTAssertTrue(
            delegate.application(UIApplication.shared, didFinishLaunchingWithOptions: nil)
        )
        XCTAssertEqual(registeredIdentifier, BackgroundRefreshRunner.identifier)
    }

    func testPairingViewKeepsConfirmForPrefilledLink() throws {
        let link = try PairLink.parse(
            "sevn://pair?h=host_abc&k=fp&t=ticket-1&d=wss%3A%2F%2Fhost.example%2Fws"
        )
        let model = PairingModel()
        model.prefill(link)
        let app = IOSAppModel(
            profileStore: AppGroupProfileStore(directory: FileManager.default.temporaryDirectory
                .appendingPathComponent("sevn-pairing-view-\(UUID().uuidString)", isDirectory: true)),
            keyStore: DeviceKeyStore(
                service: "bot.sevn.tests.pairview.\(UUID().uuidString)",
                accessGroup: nil,
                keychain: MemoryKeychain()
            ),
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: RecordingLiveActivity()
        )
        let view = PairingView(model: model, app: app)
        XCTAssertNoThrow(try view.inspect().find(button: "Confirm"))
        XCTAssertNoThrow(try view.inspect().find(text: "Host ID: host_abc"))
        XCTAssertThrowsError(
            try view.inspect().find(QRScannerView.self),
            "a prefilled link must not start the camera scanner"
        )
    }

    func testBotPanelComputerIsKeyedBySelectedBot() async throws {
        let log = try temporaryEventLog().0
        let botA = sampleBot(id: "bot_a", name: "Alpha")
        let botB = sampleBot(id: "bot_b", name: "Beta")
        let session = Session(
            connection: FakeConnection(handler: snapshotHandler(bots: [botA, botB])),
            eventLog: log,
            hostName: "Host"
        )
        try await session.start()
        let chat = ChatModel(session: session, selectedBotID: botA.id)
        let panel = IOSBotPanel(session: session, chat: chat)
        XCTAssertNoThrow(try panel.inspect().find(viewWithId: botA.id))
        chat.selectedBotID = botB.id
        XCTAssertNoThrow(try panel.inspect().find(viewWithId: botB.id))
        XCTAssertThrowsError(try panel.inspect().find(viewWithId: botA.id))
        XCTAssertEqual(SettingsView(session: session, bot: botB).computerBotID, botB.id)
    }

    func testAgentOpenObservesSessionAndTimesOut() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot(id: "bot_late", name: "Late")
        let agent = sampleAgent(id: "agent_1", botID: bot.id)
        let session = Session(
            connection: FakeConnection(handler: snapshotHandler(bots: [bot], agents: [agent])),
            eventLog: log
        )
        let waiter = Task { @MainActor in
            await IOSSessionView.waitForAgent(
                agentID: agent.id,
                session: session,
                timeout: .seconds(2)
            ) {
                session.agentsByBot.first(where: { _, agents in
                    agents.contains(where: { $0.id == agent.id })
                })?.key
            }
        }
        try await Task.sleep(for: .milliseconds(40))
        try await session.start()
        let found = await waiter.value
        XCTAssertEqual(found, bot.id)
        await session.stop()

        let emptyLog = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: emptyLog.1) }
        let empty = Session(
            connection: FakeConnection(handler: snapshotHandler()),
            eventLog: emptyLog.0
        )
        let clock = ContinuousClock()
        let start = clock.now
        let missing = await IOSSessionView.waitForAgent(
            agentID: "agent_missing",
            session: empty,
            timeout: .milliseconds(120)
        ) { nil }
        XCTAssertNil(missing)
        XCTAssertLessThan(clock.now - start, .seconds(1), "missing agents must time out promptly")
    }

    func testNotificationTapSurvivesColdStartAndClearsAfterAgentOpens() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let profile = try fixture.profile()
        let connection = FakeConnection(handler: snapshotHandler(
            bots: [sampleBot()],
            agents: [sampleAgent()]
        ))
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { _, _ in connection },
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: RecordingLiveActivity()
        )
        let delegate = IOSPushDelegate()
        delegate.enqueueNotificationTap(hostID: profile.hostID, agentID: "agent_1")
        delegate.model = app
        XCTAssertEqual(app.pendingAgentLink, AgentDeepLink(hostID: profile.hostID, agentID: "agent_1"))
        await app.bootstrap()
        XCTAssertNotNil(app.session)
        XCTAssertEqual(app.pendingAgentLink?.agentID, "agent_1")
        app.finishAgentNotification(agentID: "agent_1")
        XCTAssertNil(app.pendingAgentLink)
    }
    func testIOSBrandColorsAdaptToLightAndDarkMode() throws {
        func resolved(_ color: SwiftUI.Color, style: UIUserInterfaceStyle) -> UIColor {
            UIColor(color).resolvedColor(with: UITraitCollection(userInterfaceStyle: style))
        }
        func brightness(_ color: UIColor) -> CGFloat {
            var red: CGFloat = 0
            var green: CGFloat = 0
            var blue: CGFloat = 0
            var alpha: CGFloat = 0
            color.getRed(&red, green: &green, blue: &blue, alpha: &alpha)
            return red + green + blue
        }
        let lightBackground = resolved(SevnBrand.page, style: .light)
        let darkBackground = resolved(SevnBrand.page, style: .dark)
        XCTAssertGreaterThan(brightness(lightBackground), brightness(darkBackground))
        let lightText = resolved(SevnBrand.bodyText, style: .light)
        let darkText = resolved(SevnBrand.bodyText, style: .dark)
        XCTAssertLessThan(brightness(lightText), brightness(darkText))
        XCTAssertNotEqual(lightBackground, darkBackground)
        XCTAssertNotEqual(lightText, darkText)
    }

    func testOfflineSessionKeepsHistoryDraftAndRetries() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let profile = try fixture.profile()
        let bot = sampleBot(id: "bot_1", name: "Runner")
        let message = sampleMessage(id: "msg_stored", text: "stored hello")
        let directory = fixture.store.directory.appendingPathComponent("clients", isDirectory: true)
        let log = try EventLog(directory: directory, hostID: profile.hostID)
        try log.saveBots([bot])
        try log.saveAgents([sampleAgent(id: "agent_1", botID: bot.id)])
        try log.saveMessages([message])
        let connection = FakeConnection(handler: snapshotHandler(
            bots: [bot],
            agents: [sampleAgent(id: "agent_1", botID: bot.id)],
            messages: [message]
        ))
        await connection.failNextConnect(ConnectionError.transport("host unreachable"))
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { _, _ in connection },
            backgroundExecution: RecordingBackgroundExecution(),
            backgroundDelay: .milliseconds(40),
            liveActivityController: RecordingLiveActivity()
        )
        app.profiles = [profile]
        app.activeProfile = profile
        await app.openProfile(profile)
        let offlineSession = try XCTUnwrap(app.session, "offline host must keep its stored chat")
        let identity = offlineSession.instanceID
        XCTAssertEqual(offlineSession.messages(forBot: bot.id).map(\.id), [message.id])
        if case .offline = app.connectionPhase {
            // expected
        } else {
            XCTFail("expected offline phase, got \(app.connectionPhase)")
        }
        let chat = ChatModel(session: offlineSession, selectedBotID: bot.id)
        chat.draft = "unsent draft"
        XCTAssertEqual(chat.messages.map(\.id), [message.id])
        let offlineView = IOSSessionView(
            session: offlineSession,
            connectionPhase: app.connectionPhase,
            onRetry: {}
        )
        XCTAssertNoThrow(try offlineView.inspect().find(text: "Host offline"))
        XCTAssertNoThrow(try offlineView.inspect().find(button: "Retry"))

        await app.retryActiveProfile()
        XCTAssertEqual(app.connectionPhase, .online)
        XCTAssertEqual(app.session?.instanceID, identity)
        XCTAssertEqual(chat.draft, "unsent draft", "the session identity keeps the chat draft")

        // Background suspension keeps the same UI session; returning offline still shows it.
        await app.enterBackground()
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertNotNil(app.session, "background disconnect must keep stored messages")
        XCTAssertEqual(app.session?.instanceID, identity)
        await connection.failNextConnect(ConnectionError.transport("host offline"))
        await app.enterForeground()
        XCTAssertNotNil(app.session)
        XCTAssertEqual(app.session?.instanceID, identity)
        XCTAssertEqual(app.session?.messages(forBot: bot.id).map(\.id), [message.id])
        if case .offline = app.connectionPhase {
            // expected after returning while the host is offline
        } else {
            XCTFail("expected offline phase after foreground retry fails, got \(app.connectionPhase)")
        }
        XCTAssertEqual(chat.draft, "unsent draft")
        await app.retryActiveProfile()
        XCTAssertEqual(app.connectionPhase, .online)
    }

    func testSessionIdentityIsUniquePerSessionInstance() async throws {
        let (logA, dirA) = try temporaryEventLog()
        let (logB, dirB) = try temporaryEventLog()
        defer {
            try? FileManager.default.removeItem(at: dirA)
            try? FileManager.default.removeItem(at: dirB)
        }
        let sessionA = Session(
            connection: FakeConnection(handler: snapshotHandler()),
            eventLog: logA,
            hostName: "Same Name"
        )
        let sessionB = Session(
            connection: FakeConnection(handler: snapshotHandler()),
            eventLog: logB,
            hostName: "Same Name"
        )
        XCTAssertNotEqual(sessionA.instanceID, sessionB.instanceID)
        try await sessionA.start()
        try await sessionB.start()
        await sessionA.stop()
        await sessionB.stop()
    }

    func testLiveActivityAdoptsExistingActivitiesAndEndsDuplicates() async throws {
        let state = LiveActivityState(runningCount: 1, botName: "Builder", status: "running")
        let kept = FakeLiveActivityHandle(
            hostID: "host_1",
            deviceID: "dev_1",
            state: state,
            tokens: ["current-token"]
        )
        let duplicate = FakeLiveActivityHandle(
            hostID: "host_1",
            deviceID: "dev_1",
            state: state,
            tokens: ["duplicate-token"]
        )
        let other = FakeLiveActivityHandle(
            hostID: "host_2",
            deviceID: "dev_2",
            state: state,
            tokens: ["other-token"]
        )
        let provider = FakeLiveActivityProvider(active: [kept, duplicate, other])
        let tokens = LockedBox<[(String, String)]>([])
        let controller = IOSLiveActivityController(provider: provider) { deviceID, token in
            tokens.withLock { $0.append((deviceID, token)) }
        }
        await controller.adoptActiveActivities()
        XCTAssertFalse(kept.ended)
        XCTAssertTrue(duplicate.ended)
        XCTAssertTrue(duplicate.endedImmediately)
        XCTAssertFalse(other.ended)
        let deadline = Date().addingTimeInterval(2)
        while Date() < deadline, tokens.withLock({ $0.count }) < 2 {
            try? await Task.sleep(for: .milliseconds(20))
        }
        let registered = tokens.withLock { $0 }
        XCTAssertTrue(registered.contains { $0.0 == "dev_1" && $0.1 == "current-token" })
        XCTAssertFalse(registered.contains { $0.1 == "duplicate-token" })
        XCTAssertEqual(provider.requested.count, 0)

        let transition = try await controller.update(
            hostID: "host_1",
            deviceID: "dev_1",
            runningCount: 2,
            botName: "Builder",
            status: "running"
        )
        XCTAssertEqual(transition?.event, .update)
        XCTAssertEqual(kept.updates.count, 1)
        XCTAssertEqual(provider.requested.count, 0, "adoption must update the existing activity")

        let ended = try await controller.update(
            hostID: "host_1",
            deviceID: "dev_1",
            runningCount: 0,
            botName: "Builder",
            status: "idle"
        )
        XCTAssertEqual(ended?.event, .end)
        XCTAssertTrue(kept.ended)
    }

    func testLiveActivityStartRetriesAfterRequestFailure() async throws {
        let provider = FakeLiveActivityProvider(active: [])
        provider.requestError = ConnectionError.transport("activity unavailable")
        let controller = IOSLiveActivityController(provider: provider) { _, _ in }
        let state = (runningCount: 1, botName: "Builder", status: "running")
        do {
            _ = try await controller.update(
                hostID: "host_1",
                deviceID: "dev_1",
                runningCount: state.runningCount,
                botName: state.botName,
                status: state.status
            )
            XCTFail("expected the first start request to fail")
        } catch {}
        XCTAssertEqual(provider.requested.count, 1)
        let transition = try await controller.update(
            hostID: "host_1",
            deviceID: "dev_1",
            runningCount: state.runningCount,
            botName: state.botName,
            status: state.status
        )
        XCTAssertEqual(transition?.event, .start)
        XCTAssertEqual(provider.requested.count, 2, "a failed start must be retried")
        let again = try await controller.update(
            hostID: "host_1",
            deviceID: "dev_1",
            runningCount: state.runningCount,
            botName: state.botName,
            status: state.status
        )
        XCTAssertNil(again)
    }

    func testOpeningHostWithMissingKeyClearsOldSessionAndShowsOffline() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let hostA = try fixture.profile(hostID: "host_a")
        let hostB = try fixture.profile(hostID: "host_b")
        let connectionA = FakeConnection(handler: snapshotHandler(
            bots: [sampleBot(id: "bot_a", name: "Alpha")]
        ))
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { profile, _ in
                if profile.hostID == "host_b" {
                    throw DeviceIdentityError.missingKey
                }
                return connectionA
            },
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: RecordingLiveActivity()
        )
        app.profiles = [hostA, hostB]
        app.activeProfile = hostA
        await app.openProfile(hostA)
        let sessionA = try XCTUnwrap(app.session)
        XCTAssertEqual(app.connectionPhase, .online)

        await app.openProfile(hostB)
        XCTAssertEqual(app.activeProfile?.hostID, "host_b")
        XCTAssertNil(app.session, "host B must not show host A's session")
        XCTAssertNotEqual(app.session?.instanceID, sessionA.instanceID)
        if case .offline(let message) = app.connectionPhase {
            XCTAssertFalse(message.isEmpty)
        } else {
            XCTFail("opening a host without a key must be offline, got \(app.connectionPhase)")
        }
        let offline = IOSHostOfflineView(message: "missing key") {}
        XCTAssertNoThrow(try offline.inspect().find(text: "Host offline"))
        XCTAssertNoThrow(try offline.inspect().find(button: "Retry"))
        XCTAssertNoThrow(try offline.inspect().find(text: "missing key"))
    }

    func testLiveActivityAdoptionIgnoresEndedAndPrefersActive() async throws {
        let state = LiveActivityState(runningCount: 1, botName: "Builder", status: "running")
        let active = FakeLiveActivityHandle(
            hostID: "host_1",
            deviceID: "dev_1",
            state: state,
            tokens: [],
            activityState: .active
        )
        let stale = FakeLiveActivityHandle(
            hostID: "host_1",
            deviceID: "dev_1",
            state: state,
            tokens: [],
            activityState: .stale
        )
        let ended = FakeLiveActivityHandle(
            hostID: "host_1",
            deviceID: "dev_1",
            state: state,
            tokens: [],
            activityState: .ended
        )
        let provider = FakeLiveActivityProvider(active: [ended, stale, active])
        let controller = IOSLiveActivityController(provider: provider) { _, _ in }
        await controller.adoptActiveActivities()
        XCTAssertFalse(active.ended)
        XCTAssertTrue(stale.ended, "the non-preferred live duplicate is ended")
        XCTAssertEqual(ended.endCalls, 0, "an already-ended activity is ignored")
        let transition = try await controller.update(
            hostID: "host_1",
            deviceID: "dev_1",
            runningCount: 2,
            botName: "Builder",
            status: "running"
        )
        XCTAssertEqual(transition?.event, .update)
        XCTAssertEqual(active.updates.count, 1, "updates go to the active activity")
        XCTAssertEqual(ended.updates.count, 0, "ended activities are never adopted")
        XCTAssertEqual(provider.requested.count, 0)

        let endedOnly = FakeLiveActivityHandle(
            hostID: "host_2",
            deviceID: "dev_2",
            state: state,
            tokens: [],
            activityState: .ended
        )
        let provider2 = FakeLiveActivityProvider(active: [endedOnly])
        let controller2 = IOSLiveActivityController(provider: provider2) { _, _ in }
        await controller2.adoptActiveActivities()
        XCTAssertEqual(endedOnly.endCalls, 0)
        let started = try await controller2.update(
            hostID: "host_2",
            deviceID: "dev_2",
            runningCount: 1,
            botName: "Builder",
            status: "running"
        )
        XCTAssertEqual(started?.event, .start, "an ended activity must not be reused")
        XCTAssertEqual(provider2.requested.count, 1)
    }

    func testScrollFollowPolicyAndSurfaceContrast() {
        var follow = ChatScrollFollowState()
        XCTAssertTrue(follow.shouldFollowNewContent())
        follow.scrolled(isAtBottom: false)
        XCTAssertFalse(follow.shouldFollowNewContent())
        follow.scrolled(isAtBottom: true)
        XCTAssertTrue(follow.shouldFollowNewContent())

        func resolved(_ color: SwiftUI.Color, style: UIUserInterfaceStyle) -> UIColor {
            UIColor(color).resolvedColor(with: UITraitCollection(userInterfaceStyle: style))
        }
        for style in [UIUserInterfaceStyle.light, .dark] {
            let page = resolved(SevnBrand.page, style: style)
            let raised = resolved(SevnBrand.surfaceRaised, style: style)
            XCTAssertNotEqual(page, raised, "bubble/lane surface must differ from the page")
            var pr: CGFloat = 0, pg: CGFloat = 0, pb: CGFloat = 0, pa: CGFloat = 0
            var rr: CGFloat = 0, rg: CGFloat = 0, rb: CGFloat = 0, ra: CGFloat = 0
            page.getRed(&pr, green: &pg, blue: &pb, alpha: &pa)
            raised.getRed(&rr, green: &rg, blue: &rb, alpha: &ra)
            let difference = abs(pr - rr) + abs(pg - rg) + abs(pb - rb)
            XCTAssertGreaterThan(difference, 0.02, "surfaces are too close in \(style.rawValue)")
        }
    }

    func testIOSChatUsesBotPickerInsteadOfCutOffList() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let botA = sampleBot(id: "bot_a", name: "Alpha")
        let botB = sampleBot(id: "bot_b", name: "Beta")
        let session = Session(
            connection: FakeConnection(handler: snapshotHandler(bots: [botA, botB])),
            eventLog: log
        )
        try await session.start()
        let chat = ChatModel(session: session, selectedBotID: botA.id)
        let view = ChatView(session: session, model: chat)
        let picker = try view.inspect().find(IOSBotSwitcherView.self)
        XCTAssertEqual(try picker.actualView().model.selectedBotID, botA.id)
        XCTAssertThrowsError(try view.inspect().find(BotListView.self))
        await session.stop()
    }

    func testOpeningHostAfterSuspendedStartDoesNotShowStaleHostSession() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let hostA = try fixture.profile(hostID: "host_a", deviceID: "dev_a")
        let hostB = try fixture.profile(hostID: "host_b", deviceID: "dev_b")
        let connectionA = FakeConnection(handler: snapshotHandler())
        let connectionB = FakeConnection(handler: snapshotHandler())
        await connectionA.blockConnect()
        let byHost = LockedBox(["host_a": connectionA, "host_b": connectionB])
        let app = IOSAppModel(
            profileStore: fixture.store,
            keyStore: fixture.keyStore,
            connectionFactory: { profile, _ in byHost.withLock { $0[profile.hostID]! } },
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: RecordingLiveActivity()
        )
        app.profiles = [hostA, hostB]
        app.activeProfile = hostA
        let openA = Task { await app.openProfile(hostA) }
        let startedA = await waitForCondition {
            await connectionA.operations.contains("connect:0")
        }
        XCTAssertTrue(startedA)
        await app.openProfile(hostB)
        let sessionB = try XCTUnwrap(app.session)
        XCTAssertEqual(app.activeProfile?.hostID, "host_b")

        await connectionA.releaseConnect()
        await openA.value
        XCTAssertEqual(app.activeProfile?.hostID, "host_b")
        XCTAssertEqual(app.session?.instanceID, sessionB.instanceID)
        XCTAssertEqual(app.sessionHostID, "host_b")
        XCTAssertTrue(app.session(for: "host_b") === sessionB)
        XCTAssertNil(app.session(for: "host_a"))
    }

    func testRepairingHostReplacesSessionWhileOldStartIsInFlight() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let oldProfile = try fixture.profile(hostID: "host_1", deviceID: "dev_old")
        let connectionOld = FakeConnection(handler: snapshotHandler())
        await connectionOld.blockConnect()
        let connectionNew = FakeConnection(handler: snapshotHandler())
        let newKey = DeviceSigningKey()
        let newProfile = RemoteHostProfile(
            hostID: "host_1",
            name: "Repaired Host",
            hostPubkey: newKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: newKey.rawPublicKey),
            deviceID: "dev_new",
            scope: .member,
            directURL: "wss://host.example/ws"
        )
        let state = LiveActivityState(runningCount: 1, botName: "Builder", status: "running")
        let oldHandle = FakeLiveActivityHandle(
            hostID: "host_1",
            deviceID: "dev_old",
            state: state,
            tokens: []
        )
        let provider = FakeLiveActivityProvider(active: [oldHandle])
        let controller = IOSLiveActivityController(provider: provider) { _, _ in }
        await controller.adoptActiveActivities()
        let store = fixture.store
        let app = IOSAppModel(
            profileStore: store,
            keyStore: fixture.keyStore,
            connectionFactory: { profile, _ in
                profile.deviceID == "dev_new" ? connectionNew : connectionOld
            },
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: controller,
            pairing: { _, _ in
                try store.upsert(newProfile)
                return newProfile
            }
        )
        app.profiles = [oldProfile]
        app.activeProfile = oldProfile
        let openOld = Task { await app.openProfile(oldProfile) }
        let oldStarted = await waitForCondition {
            await connectionOld.operations.contains("connect:0")
        }
        XCTAssertTrue(oldStarted)
        let oldSession = try XCTUnwrap(app.session)
        XCTAssertEqual(app.sessionHostID, "host_1")
        try? await app.registerActivityToken(deviceID: "dev_old", token: "old-token")
        XCTAssertEqual(app.pendingActivityTokens["dev_old"], "old-token")

        let link = try PairLink.parse(
            "sevn://pair?h=host_1&k=fp&t=ticket&d=wss%3A%2F%2Fhost.example%2Fws"
        )
        let paired = await app.pair(link: link, deviceName: "Phone")
        XCTAssertEqual(paired, newProfile)
        let newSession = try XCTUnwrap(app.session)
        XCTAssertNotEqual(newSession.instanceID, oldSession.instanceID)
        XCTAssertEqual(app.activeProfile, newProfile)
        XCTAssertEqual(app.sessionHostID, "host_1")
        XCTAssertTrue(oldHandle.ended, "the old device's activity must be ended on re-pair")
        XCTAssertNil(app.pendingActivityTokens["dev_old"])
        let newConnected = await waitForCondition {
            await connectionNew.operations.contains("connect:0")
        }
        XCTAssertTrue(newConnected, "the new pairing must use the new device id")

        await connectionOld.releaseConnect()
        await openOld.value
        XCTAssertEqual(app.session?.instanceID, newSession.instanceID)
        XCTAssertEqual(app.activeProfile, newProfile)
        XCTAssertEqual(app.sessionHostID, "host_1")
    }

    func testRepairingHostForgetsLifecycleControllerBeforeTeardownAwaits() async throws {
        let fixture = try ProfileFixture()
        defer { fixture.cleanup() }
        let oldProfile = try fixture.profile(hostID: "host_order", deviceID: "dev_old")
        let connectionOld = FakeConnection(handler: snapshotHandler())
        let connectionNew = FakeConnection(handler: snapshotHandler())
        let newKey = DeviceSigningKey()
        let newProfile = RemoteHostProfile(
            hostID: "host_order",
            name: "New Host",
            hostPubkey: newKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: newKey.rawPublicKey),
            deviceID: "dev_new",
            scope: .member,
            directURL: "wss://host.example/ws"
        )
        let requested = LockedBox<[String]>([])
        let store = fixture.store
        let app = IOSAppModel(
            profileStore: store,
            keyStore: fixture.keyStore,
            connectionFactory: { profile, _ in
                requested.withLock { $0.append(profile.deviceID) }
                return profile.deviceID == "dev_new" ? connectionNew : connectionOld
            },
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: RecordingLiveActivity(),
            pairing: { _, _ in
                try store.upsert(newProfile)
                return newProfile
            }
        )
        app.profiles = [oldProfile]
        app.activeProfile = oldProfile
        await app.openProfile(oldProfile)
        let oldSession = try XCTUnwrap(app.session)
        await connectionOld.blockClose()

        let link = try PairLink.parse(
            "sevn://pair?h=host_order&k=fp&t=ticket&d=wss%3A%2F%2Fhost.example%2Fws"
        )
        let pairing = Task { await app.pair(link: link, deviceName: "Phone") }
        let stopping = await waitForCondition {
            await connectionOld.isWaitingForClose
        }
        XCTAssertTrue(stopping)
        await app.enterForeground()
        await connectionOld.releaseClose()
        _ = await pairing.value

        let oldProfileRequests = requested.withLock { $0.filter { $0 == "dev_old" } }
        XCTAssertEqual(
            oldProfileRequests.count,
            1,
            "foreground during teardown must not start the old profile again"
        )
        let newSession = try XCTUnwrap(app.session)
        XCTAssertNotEqual(newSession.instanceID, oldSession.instanceID)
        XCTAssertEqual(app.activeProfile, newProfile)
        XCTAssertEqual(app.sessionHostID, "host_order")
        XCTAssertTrue(requested.withLock { $0.contains("dev_new") })
    }

    func testAdoptedStaleLiveActivityRefreshesOnIdenticalFirstState() async throws {
        let state = LiveActivityState(runningCount: 1, botName: "Builder", status: "running")
        let handle = FakeLiveActivityHandle(
            hostID: "host_1",
            deviceID: "dev_1",
            state: state,
            tokens: [],
            activityState: .stale
        )
        let provider = FakeLiveActivityProvider(active: [handle])
        let controller = IOSLiveActivityController(provider: provider) { _, _ in }
        await controller.adoptActiveActivities()
        XCTAssertFalse(handle.ended)
        let before = Date()
        let first = try await controller.update(
            hostID: "host_1",
            deviceID: "dev_1",
            runningCount: state.runningCount,
            botName: state.botName,
            status: state.status
        )
        XCTAssertEqual(first?.event, .update, "the first connected refresh must update an adopted activity")
        XCTAssertEqual(handle.updates.count, 1)
        XCTAssertEqual(handle.updates.first?.0, state)
        XCTAssertGreaterThan(handle.updates.first?.1 ?? .distantPast, before)
        let second = try await controller.update(
            hostID: "host_1",
            deviceID: "dev_1",
            runningCount: state.runningCount,
            botName: state.botName,
            status: state.status
        )
        XCTAssertNil(second, "only the first refresh after adoption refreshes an unchanged state")
        XCTAssertEqual(handle.updates.count, 1)
        XCTAssertTrue(provider.requested.isEmpty)
    }

    func testMissingAgentSetsNoticeAndPendingLinkCanClear() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let session = Session(
            connection: FakeConnection(handler: snapshotHandler()),
            eventLog: log
        )
        let chat = ChatModel(session: session)
        let link = AgentDeepLink(hostID: "host_1", agentID: "agent_missing")
        let found = await IOSSessionView.applyPendingAgent(
            link: link,
            session: session,
            chat: chat,
            timeout: .milliseconds(80)
        )
        XCTAssertFalse(found)
        XCTAssertEqual(chat.errorMessage, "Agent wasn't found on this host.")
        let app = IOSAppModel(
            profileStore: AppGroupProfileStore(directory: directory),
            keyStore: DeviceKeyStore(
                service: "bot.sevn.tests.missing.agent.\(UUID().uuidString)",
                accessGroup: nil,
                keychain: MemoryKeychain()
            ),
            backgroundExecution: RecordingBackgroundExecution(),
            liveActivityController: RecordingLiveActivity()
        )
        app.pendingAgentLink = link
        app.clearPendingAgentLink()
        XCTAssertNil(app.pendingAgentLink)
    }
}

@MainActor
private final class FakeLiveActivityHandle: LiveActivityHandle {
    let hostID: String
    let deviceID: String
    let activityState: LiveActivityHandleState
    var currentState: LiveActivityState
    private let tokens: [String]
    private(set) var observedTokens = 0
    private(set) var updates: [(LiveActivityState, Date)] = []
    private(set) var ended = false
    private(set) var endedImmediately = false
    private(set) var endCalls = 0

    init(
        hostID: String,
        deviceID: String,
        state: LiveActivityState,
        tokens: [String],
        activityState: LiveActivityHandleState = .active
    ) {
        self.hostID = hostID
        self.deviceID = deviceID
        self.currentState = state
        self.tokens = tokens
        self.activityState = activityState
    }

    func pushTokenUpdates() -> AsyncStream<String> {
        observedTokens += 1
        let tokens = self.tokens
        return AsyncStream { continuation in
            for token in tokens { continuation.yield(token) }
            continuation.finish()
        }
    }

    func update(state: LiveActivityState, staleDate: Date) async {
        currentState = state
        updates.append((state, staleDate))
    }

    func end(state: LiveActivityState, staleDate: Date, dismissalDate: Date?) async {
        currentState = state
        ended = true
        endedImmediately = dismissalDate == nil
        endCalls += 1
    }
}

@MainActor
private final class FakeLiveActivityProvider: LiveActivityProviding {
    var active: [any LiveActivityHandle]
    var requestError: Error?
    private(set) var requested: [(String, String)] = []
    private(set) var created: [FakeLiveActivityHandle] = []

    init(active: [any LiveActivityHandle]) {
        self.active = active
    }

    func activeActivities() -> [any LiveActivityHandle] { active }

    func request(
        hostID: String,
        deviceID: String,
        state: LiveActivityState,
        staleDate: Date
    ) throws -> any LiveActivityHandle {
        requested.append((hostID, deviceID))
        if let requestError {
            self.requestError = nil
            throw requestError
        }
        let handle = FakeLiveActivityHandle(
            hostID: hostID,
            deviceID: deviceID,
            state: state,
            tokens: []
        )
        created.append(handle)
        return handle
    }

}
