import Foundation
import SevnContracts
import SevnKit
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

    func profile(hostID: String = "host_1") throws -> RemoteHostProfile {
        let key = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: hostID,
            name: "Test Host",
            hostPubkey: key.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: key.rawPublicKey),
            deviceID: "dev_1",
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
        XCTAssertNil(app.session, "a failed first start must not stay in sessions")
        await app.openProfile(profile)
        XCTAssertNotNil(app.session, "the host can retry after the failed start")
        await app.enterBackground()
        XCTAssertEqual(background.began, 1, "the 30s delay needs a background task")
        try? await Task.sleep(for: .milliseconds(120))
        XCTAssertNil(app.session, "disconnectAll must clear session")
        XCTAssertEqual(liveActivity.hostOfflineCount, 0, "background disconnect keeps the activity for push")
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
        let deadline = Date().addingTimeInterval(2)
        while Date() < deadline, liveActivity.hostOfflineCount == 0 {
            try? await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertGreaterThanOrEqual(liveActivity.hostOfflineCount, 1)
        XCTAssertTrue(liveActivity.activityCalls.contains("offline:0"))
        await app.enterBackground()
        try? await Task.sleep(for: .milliseconds(40))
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

    func testAgentOpenWaitsForAgentToArrive() async {
        var arrivedBot: String?
        let waiter = Task { @MainActor in
            await IOSSessionView.waitForAgent(agentID: "agent_1", pollInterval: .milliseconds(10)) {
                arrivedBot
            }
        }
        try? await Task.sleep(for: .milliseconds(40))
        arrivedBot = "bot_late"
        let bot = await waiter.value
        XCTAssertEqual(bot, "bot_late")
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
}
