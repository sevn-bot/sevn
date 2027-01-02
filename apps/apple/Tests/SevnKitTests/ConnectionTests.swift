import Combine
import Foundation
import SevnContracts
import SevnKit
import XCTest

final class FakeServer: @unchecked Sendable {
    private let lock = NSLock()
    private var stored: [FakeTransport] = []
    private let failFirstTransportAfterSendCount: Int?

    init(failFirstTransportAfterSendCount: Int? = nil) {
        self.failFirstTransportAfterSendCount = failFirstTransportAfterSendCount
    }

    func make(_ url: URL) -> any FrameTransport {
        lock.lock()
        let shouldFail = stored.isEmpty ? failFirstTransportAfterSendCount : nil
        let transport = FakeTransport(failAfterSendCount: shouldFail)
        stored.append(transport)
        lock.unlock()
        return transport
    }

    var count: Int {
        lock.lock()
        defer { lock.unlock() }
        return stored.count
    }

    var latest: FakeTransport? {
        lock.lock()
        defer { lock.unlock() }
        return stored.last
    }

    func waitForTransport(timeout: TimeInterval = 2) async -> FakeTransport? {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if let latest { return latest }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        return latest
    }

    func waitForCount(_ count: Int, timeout: TimeInterval = 2) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if self.count >= count { return true }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        return self.count >= count
    }

    func waitForSent(_ count: Int, timeout: TimeInterval = 2) async -> [String] {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            let sent = latest?.sentTexts() ?? []
            if sent.count >= count { return sent }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        return latest?.sentTexts() ?? []
    }
}

final class FakeTransport: FrameTransport, @unchecked Sendable {
    private let lock = NSLock()
    private var sent: [String] = []
    private var incoming: [String] = []
    private var waiters: [CheckedContinuation<String, Error>] = []
    private var failure: Error?
    private var closed = false
    private let failAfterSendCount: Int?

    init(failAfterSendCount: Int? = nil) {
        self.failAfterSendCount = failAfterSendCount
    }

    private func withLock<T>(_ body: () throws -> T) rethrows -> T {
        lock.lock()
        defer { lock.unlock() }
        return try body()
    }

    func send(_ text: String) async throws {
        let shouldFail: Bool = try withLock {
            if closed {
                throw TransportClosed(code: 1000, reason: "closed")
            }
            sent.append(text)
            return failAfterSendCount == sent.count
        }
        if shouldFail {
            fail(TransportClosed(code: nil, reason: "host closed before welcome"))
            try? await Task.sleep(nanoseconds: 20_000_000)
        }
    }

    func receive() async throws -> String {
        try await withCheckedThrowingContinuation { continuation in
            let outcome: Result<String, Error>? = withLock {
                if let failure { return .failure(failure) }
                // Like URLSession: a receive that starts after close fails instead of waiting.
                if closed { return .failure(TransportClosed(code: 1000, reason: "closed")) }
                if !incoming.isEmpty { return .success(incoming.removeFirst()) }
                waiters.append(continuation)
                return nil
            }
            if let outcome {
                continuation.resume(with: outcome)
            }
        }
    }

    func push(_ text: String) {
        let waiter: CheckedContinuation<String, Error>? = withLock {
            if waiters.isEmpty {
                incoming.append(text)
                return nil
            }
            return waiters.removeFirst()
        }
        waiter?.resume(returning: text)
    }

    func push(_ frame: ProtocolFrame) throws {
        push(try FrameCodec.encode(frame))
    }

    func fail(_ error: Error) {
        let pending = withLock {
            failure = error
            let current = waiters
            waiters = []
            return current
        }
        for waiter in pending {
            waiter.resume(throwing: error)
        }
    }

    func close(code: Int, reason: String) async {
        let pending: [CheckedContinuation<String, Error>] = withLock {
            closed = true
            let current = waiters
            waiters = []
            return current
        }
        for waiter in pending {
            waiter.resume(throwing: TransportClosed(code: code, reason: reason))
        }
    }

    func sentTexts() -> [String] {
        withLock { sent }
    }

    var isClosed: Bool {
        withLock { closed }
    }
}

private final class TimeoutSequence: @unchecked Sendable {
    private let lock = NSLock()
    private let values: [Duration]
    private var index = 0

    init(_ values: [Duration]) {
        self.values = values
    }

    func next() -> Duration {
        lock.withLock {
            let value = values[min(index, values.count - 1)]
            index += 1
            return value
        }
    }
}

final class ConnectionTests: XCTestCase {
    private func waitForSyncRequest(
        _ connection: FakeConnection,
        timeout: TimeInterval = 3
    ) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if await connection.requests.contains(where: { $0.method == "sync.since" }) {
                return true
            }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        return await connection.requests.contains(where: { $0.method == "sync.since" })
    }

    private func waitUntilAsync(
        timeout: TimeInterval = 4,
        _ condition: @escaping @Sendable () async -> Bool
    ) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if await condition() { return true }
            try? await Task.sleep(nanoseconds: 10_000_000)
        }
        return await condition()
    }

    private func connected(
        server: FakeServer,
        token: String = "loopback-token"
    ) async throws -> WebSocketConnection {
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            token: token,
            transportFactory: server.make,
            reconnectBaseMillis: 1,
            reconnectMaxMillis: 5
        )
        let task = Task { try await connection.connect() }
        let maybeTransport = await server.waitForTransport()
        let transport = try XCTUnwrap(maybeTransport)
        let sent = await server.waitForSent(2)
        XCTAssertEqual(sent.count, 2)
        try transport.push(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        try await task.value
        return connection
    }

    func testEventLogAndProfilesUsePrivatePermissionsAndRepairExisting() throws {
        let parent = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-private-\(UUID().uuidString)", isDirectory: true)
        let home = parent.appendingPathComponent("home", isDirectory: true)
        let clients = home.appendingPathComponent("clients", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: parent) }
        try FileManager.default.createDirectory(
            at: clients,
            withIntermediateDirectories: true
        )
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: home.path
        )
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: clients.path
        )
        let profilesURL = clients.appendingPathComponent("profiles.json")
        try Data("[]".utf8).write(to: profilesURL)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o644],
            ofItemAtPath: profilesURL.path
        )
        let profile = HostProfiles.localDefault()
        try HostProfiles.save([profile], to: profilesURL)
        func permissions(_ url: URL) throws -> Int {
            let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
            return try XCTUnwrap(attributes[.posixPermissions] as? NSNumber).intValue
        }
        XCTAssertEqual(try permissions(home), 0o700)
        XCTAssertEqual(try permissions(clients), 0o700)
        XCTAssertEqual(try permissions(profilesURL), 0o600)
        XCTAssertEqual(try HostProfiles.load(from: profilesURL), [profile])

        try FileManager.default.setAttributes(
            [.posixPermissions: 0o644],
            ofItemAtPath: profilesURL.path
        )
        _ = try HostProfiles.load(from: profilesURL)
        XCTAssertEqual(try permissions(profilesURL), 0o600)

        let logURL = clients.appendingPathComponent("local.sqlite")
        let created = FileManager.default.createFile(
            atPath: logURL.path,
            contents: nil,
            attributes: [.posixPermissions: 0o644]
        )
        XCTAssertTrue(created)
        let log = try EventLog(path: logURL)
        XCTAssertEqual(try log.lastSeq(), 0)
        XCTAssertEqual(try permissions(home), 0o700)
        XCTAssertEqual(try permissions(clients), 0o700)
        XCTAssertEqual(try permissions(logURL), 0o600)
    }

    func testTokenFileWriteUsesPrivatePermissionsAndRepairsExisting() throws {
        let parent = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-token-perm-\(UUID().uuidString)", isDirectory: true)
        let home = parent.appendingPathComponent("home", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: parent) }
        try TokenFile.write("first-token", home: home)
        let runDirectory = TokenFile.tokenURL(home: home).deletingLastPathComponent()
        func permissions(_ url: URL) throws -> Int {
            let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
            return try XCTUnwrap(attributes[.posixPermissions] as? NSNumber).intValue
        }
        XCTAssertEqual(try permissions(home), 0o700)
        XCTAssertEqual(try permissions(runDirectory), 0o700)
        XCTAssertEqual(try permissions(TokenFile.tokenURL(home: home)), 0o600)
        XCTAssertEqual(try TokenFile.read(home: home), "first-token")

        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: home.path
        )
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755],
            ofItemAtPath: runDirectory.path
        )
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o644],
            ofItemAtPath: TokenFile.tokenURL(home: home).path
        )
        try TokenFile.write("second-token", home: home)
        XCTAssertEqual(try permissions(home), 0o700)
        XCTAssertEqual(try permissions(runDirectory), 0o700)
        XCTAssertEqual(try permissions(TokenFile.tokenURL(home: home)), 0o600)
        XCTAssertEqual(try TokenFile.read(home: home), "second-token")
    }

    func testCLIHomeTokenSourceRoundTripsAndResolvesToken() async throws {
        let parent = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-cli-home-\(UUID().uuidString)", isDirectory: true)
        let home = parent.appendingPathComponent("home", isDirectory: true)
        let store = parent.appendingPathComponent("profiles.json")
        defer { try? FileManager.default.removeItem(at: parent) }
        try TokenFile.write("cli-home-token", home: home)
        let profile = HostProfile(
            hostID: "cli",
            name: "CLI host",
            url: "ws://127.0.0.1:8787/ws",
            tokenSource: .tokenHome(home.path),
            kind: .local
        )
        try HostProfiles.save([profile], to: store)
        let loaded = try XCTUnwrap(try HostProfiles.load(from: store).first)
        XCTAssertEqual(loaded.tokenSource, .tokenHome(home.path))
        let token = try await TokenResolver.token(for: loaded.tokenSource)
        XCTAssertEqual(token, "cli-home-token")
    }

    func testHandshakeWithTokenFile() async throws {
        let home = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-token-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: home) }
        try TokenFile.write("secret-token-value", home: home)
        XCTAssertEqual(try TokenFile.read(home: home), "secret-token-value")

        let server = FakeServer()
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            tokenProvider: { try TokenFile.read(home: home) },
            transportFactory: server.make,
            reconnectBaseMillis: 1,
            reconnectMaxMillis: 5
        )
        let task = Task { try await connection.connect() }
        let maybeTransport = await server.waitForTransport()
        let transport = try XCTUnwrap(maybeTransport)
        let sent = await server.waitForSent(2)
        XCTAssertEqual(sent.count, 2)
        let helloFrame = try FrameCodec.decode(sent[0])
        guard case .hello(let hello) = helloFrame else {
            return XCTFail("first frame must be hello")
        }
        XCTAssertEqual(hello.proto, [1, 1])
        XCTAssertEqual(hello.caps, ["files"])
        XCTAssertEqual(hello.client, "apple-macos")
        let authFrame = try FrameCodec.decode(sent[1])
        guard case .authToken(let auth) = authFrame else {
            return XCTFail("second frame must be auth")
        }
        XCTAssertEqual(auth.token, "secret-token-value")
        try transport.push(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        try await task.value
        let status = await connection.status()
        XCTAssertEqual(status, .connected)
        await connection.close()
    }

    func testFreshLogAdoptsFirstWelcomeHostSeq() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let base = snapshotHandler(bots: [bot], agents: [agent], hostSeq: 10)
        let connection = FakeConnection(welcomeHostSeq: 10, handler: base)
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        let syncCalls = await connection.requests.filter { $0.method == "sync.since" }
        XCTAssertEqual(
            syncCalls.map { $0.params["seq"]?.intValue },
            [10],
            "first welcome host_seq is the baseline for a fresh local log"
        )
        let seq = await MainActor.run { session.lastSeq }
        XCTAssertEqual(seq, 10)
        let events = try log.events()
        XCTAssertTrue(events.isEmpty)
        await session.stop()
    }

    func testLiveMessageAndTickFetchUnknownLaneAgent() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let newAgent = sampleAgent(
            id: "agent_new",
            botID: "bot_1",
            threadID: "thread_new",
            title: "New lane"
        )
        let base = snapshotHandler(bots: [bot], agents: [])
        let connection = FakeConnection { method, params in
            if method == "agents.get" {
                XCTAssertEqual(params["agent_id"]?.stringValue, "agent_new")
                return encodedObject(newAgent)
            }
            return try await base(method, params)
        }
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        await connection.emitTick(
            kind: "turn.delta",
            data: ["agent_id": .string("agent_new"), "text": .string("Hel")]
        )
        await connection.emitTick(
            kind: "turn.delta",
            data: ["agent_id": .string("agent_new"), "text": .string("lo")]
        )
        await connection.emitEvent(
            seq: 1,
            kind: "message.created",
            data: [
                "message_id": .string("msg_new"),
                "thread_id": .string("thread_new"),
                "turn_id": .string("turn_new"),
                "agent_id": .string("agent_new"),
                "role": .string("user"),
                "parts": .array([.object(["type": .string("text"), "text": .string("first")])]),
            ]
        )
        let updated = await waitUntil {
            session.streaming["agent_new"] == "Hello"
                && session.messages(forBot: "bot_1").map(\.id) == ["msg_new"]
        }
        XCTAssertTrue(updated, "new lane agent is fetched for live ticks and messages")
        let agentIDs = await MainActor.run { session.agents(forBot: "bot_1").map(\.id) }
        XCTAssertEqual(agentIDs, ["agent_new"])
        let gets = await connection.requests.filter { $0.method == "agents.get" }
        XCTAssertEqual(gets.count, 1)
        await session.stop()
    }

    func testBotUpdatedProjectionAppliesAllChangedFields() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let connection = FakeConnection(handler: snapshotHandler(bots: [bot], agents: [agent]))
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        await connection.emitEvent(
            seq: 1,
            kind: "bot.updated",
            data: [
                "bot_id": .string("bot_1"),
                "name": .string("Renamed"),
                "title": .string("New title"),
                "scope": .string("team"),
                "instructions": .string("New instructions"),
                "avatar": .string("avatar-new"),
                "runtime": .string("codex"),
                "model": .string("gpt-5"),
                "effort": .string("high"),
                "access": .string("full"),
                "approval_policy": .string("auto"),
                "folder_id": .string("folder_2"),
                "paused": .bool(true),
                "can_create_bots": .bool(false),
                "notifications": .bool(true),
                "reply_aloud": .bool(true),
                "network": .string("on"),
                "computer_use": .bool(true),
                "browser_enabled": .bool(false),
                "backup_runtime": .string("claude_code"),
                "backup_model": .string("claude"),
            ]
        )
        let updated = await waitUntil { session.lastSeq == 1 }
        XCTAssertTrue(updated)
        var expected = bot
        expected.name = "Renamed"
        expected.title = "New title"
        expected.scope = "team"
        expected.instructions = "New instructions"
        expected.avatar = "avatar-new"
        expected.runtime = "codex"
        expected.model = "gpt-5"
        expected.effort = "high"
        expected.access = .full
        expected.approval_policy = .auto
        expected.folder_id = "folder_2"
        expected.paused = true
        expected.can_create_bots = false
        expected.notifications = true
        expected.reply_aloud = true
        expected.network = .on
        expected.computer_use = true
        expected.browser_enabled = false
        expected.backup_runtime = "claude_code"
        expected.backup_model = "claude"
        let inMemory = await MainActor.run { session.bots.first }
        XCTAssertEqual(inMemory, expected)
        XCTAssertEqual(try log.bots().first, expected)

        await connection.emitEvent(
            seq: 2,
            kind: "bot.updated",
            data: [
                "bot_id": .string("bot_1"),
                "paused": .bool(false),
                "effort": .null,
                "folder_id": .null,
                "backup_runtime": .null,
                "backup_model": .null,
            ]
        )
        let cleared = await waitUntil { session.lastSeq == 2 && session.bots.first?.paused == false }
        XCTAssertTrue(cleared)
        expected.paused = false
        expected.effort = nil
        expected.folder_id = nil
        expected.backup_runtime = nil
        expected.backup_model = nil
        let clearedMemory = await MainActor.run { session.bots.first }
        XCTAssertEqual(clearedMemory, expected)
        XCTAssertEqual(try log.bots().first, expected)
        await session.stop()
    }

    func testBotDeletedRemovesPersistedAgentsAndMessagesAcrossReload() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let message = sampleMessage(id: "msg_orphan", agentID: "agent_1", text: "remove me")
        let connection = FakeConnection(handler: snapshotHandler(
            bots: [bot],
            agents: [agent],
            messages: [message]
        ))
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        let initialIDs = await MainActor.run {
            session.messages(forThread: message.thread_id).map(\.id)
        }
        XCTAssertEqual(initialIDs, ["msg_orphan"])
        await connection.emitEvent(
            seq: 1,
            kind: "bot.deleted",
            data: ["bot_id": .string("bot_1")]
        )
        let deleted = await waitUntil {
            session.lastSeq == 1 && session.bots.isEmpty
                && session.agents(forBot: "bot_1").isEmpty
                && session.messages(forThread: message.thread_id).isEmpty
        }
        XCTAssertTrue(deleted)
        XCTAssertTrue(try log.bots().isEmpty)
        XCTAssertTrue(try log.agents().isEmpty)
        XCTAssertTrue(try log.messages().isEmpty)
        let reloaded = await MainActor.run { Session(connection: FakeConnection(), eventLog: log) }
        let reloadedAgents = await MainActor.run { reloaded.agents(forBot: "bot_1") }
        let reloadedMessages = await MainActor.run { reloaded.messages(forThread: message.thread_id) }
        XCTAssertTrue(reloadedAgents.isEmpty)
        XCTAssertTrue(reloadedMessages.isEmpty)
        await session.stop()
    }

    func testRouteCorrectedMovesMessageAndFetchesTargetAgent() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let oldAgent = sampleAgent(
            id: "agent_old",
            botID: "bot_1",
            threadID: "thread_old",
            title: "Old lane"
        )
        let newAgent = sampleAgent(
            id: "agent_new",
            botID: "bot_1",
            threadID: "thread_new",
            title: "New lane"
        )
        let message = sampleMessage(
            id: "msg_move",
            threadID: "thread_old",
            agentID: "agent_old",
            text: "move me"
        )
        let base = snapshotHandler(bots: [bot], agents: [oldAgent], messages: [message])
        let connection = FakeConnection { method, params in
            if method == "agents.get" {
                XCTAssertEqual(params["agent_id"]?.stringValue, "agent_new")
                return encodedObject(newAgent)
            }
            return try await base(method, params)
        }
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        await connection.emitEvent(
            seq: 1,
            kind: "route.corrected",
            data: [
                "message_id": .string("msg_move"),
                "job_id": .string("job_1"),
                "agent_id": .string("agent_new"),
            ]
        )
        let moved = await waitUntil {
            session.messages(forAgent: "agent_new").map(\.id) == ["msg_move"]
                && session.messages(forThread: "thread_old").isEmpty
        }
        XCTAssertTrue(moved, "route.corrected moves the message to the fetched target lane")
        let known = await MainActor.run {
            session.agents(forBot: "bot_1").contains { $0.id == "agent_new" }
        }
        XCTAssertTrue(known)
        let stored = try log.messages().first { $0.id == "msg_move" }
        XCTAssertEqual(stored?.agent_id, "agent_new")
        XCTAssertEqual(stored?.thread_id, "thread_new")
        await session.stop()
    }

    func testHelloDoesNotAdvertiseAguiEventsCap() async throws {
        let server = FakeServer()
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            token: "t",
            transportFactory: server.make,
            reconnectBaseMillis: 1,
            reconnectMaxMillis: 5
        )
        let task = Task { try await connection.connect() }
        let sent = await server.waitForSent(1)
        let hello = try XCTUnwrap(try? FrameCodec.decode(sent[0]))
        guard case .hello(let frame) = hello else {
            return XCTFail("expected hello")
        }
        XCTAssertFalse(frame.caps.contains("agui_events"), "Session handles raw evt/tick frames")
        XCTAssertTrue(frame.caps.contains("files"))
        await connection.close()
        _ = try? await task.value
    }

    func testLiveRawEventAndTickOverWebSocketUpdateSession() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let server = FakeServer()
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            token: "t",
            transportFactory: server.make,
            reconnectBaseMillis: 1,
            reconnectMaxMillis: 5
        )
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        let startTask = Task { try await session.start() }
        let maybeTransport = await server.waitForTransport()
        let transport = try XCTUnwrap(maybeTransport)
        let sent = await server.waitForSent(2)
        let helloFrame = try FrameCodec.decode(sent[0])
        guard case .hello(let hello) = helloFrame else {
            return XCTFail("expected hello")
        }
        XCTAssertEqual(hello.caps, ["files"])
        try transport.push(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))

        var answered = Set<String>()
        var answeredSync = false
        let deadline = Date().addingTimeInterval(2)
        while Date() < deadline {
            let texts = transport.sentTexts()
            var sawNew = false
            for text in texts {
                guard let frame = try? FrameCodec.decode(text),
                      case .req(let req) = frame,
                      !answered.contains(req.id) else { continue }
                answered.insert(req.id)
                sawNew = true
                switch req.m {
                case "bots.list":
                    try transport.push(ProtocolFrame.res(
                        Res(id: req.id, r: encodedObject(BotsListResult(bots: [sampleBot()])))
                    ))
                case "agents.list":
                    try transport.push(ProtocolFrame.res(
                        Res(id: req.id, r: encodedObject(AgentsListResult(agents: [sampleAgent()])))
                    ))
                case "messages.list":
                    try transport.push(ProtocolFrame.res(
                        Res(id: req.id, r: encodedObject(MessagesListResult(messages: [], next_cursor: nil)))
                    ))
                case "pending.list":
                    try transport.push(ProtocolFrame.res(
                        Res(id: req.id, r: encodedObject(PendingListResult(pending: [])))
                    ))
                case "sync.since":
                    answeredSync = true
                    try transport.push(ProtocolFrame.res(
                        Res(id: req.id, r: encodedObject(SyncSinceResult(host_seq: 0, more: false, next_seq: 0)))
                    ))
                default:
                    try transport.push(ProtocolFrame.res(
                        Res(e: ErrorBody(code: "method_not_found", message: req.m), id: req.id)
                    ))
                }
            }
            if answeredSync && !sawNew { break }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        try await startTask.value

        try transport.push(ProtocolFrame.tick(
            Tick(d: ["agent_id": .string("agent_1"), "text": .string("live")], k: "turn.delta")
        ))
        try transport.push(ProtocolFrame.evt(
            Evt(
                d: [
                    "message_id": .string("msg_live"),
                    "thread_id": .string("thread_1"),
                    "turn_id": .string("turn_1"),
                    "agent_id": .string("agent_1"),
                    "role": .string("assistant"),
                    "parts": .array([.object(["type": .string("text"), "text": .string("fresh")])]),
                ],
                k: "message.created",
                s: 1
            )
        ))
        let streamed = await waitUntil { session.streaming["agent_1"] == "live" }
        XCTAssertTrue(streamed, "raw turn.delta tick must stream")
        let messaged = await waitUntil { session.messages(forBot: "bot_1").map(\.id) == ["msg_live"] }
        XCTAssertTrue(messaged, "raw message.created evt must appear")
        await session.stop()
    }

    func testCallCorrelatesAndOpIdForMutating() async throws {
        let server = FakeServer()
        let connection = try await connected(server: server)
        let transport = try XCTUnwrap(server.latest)

        async let first: JSONObject = connection.request(
            method: "messages.send",
            params: ["bot_id": .string("bot_1"), "text": .string("hi")]
        )
        async let second: JSONObject = connection.request(
            method: "bots.list",
            params: [:]
        )
        let sent = await server.waitForSent(4)
        let frames = try sent.suffix(2).map { try FrameCodec.decode($0) }
        let requests = frames.compactMap { frame -> Req? in
            if case .req(let req) = frame { return req }
            return nil
        }
        XCTAssertEqual(requests.count, 2)
        let send = try XCTUnwrap(requests.first(where: { $0.m == "messages.send" }))
        let list = try XCTUnwrap(requests.first(where: { $0.m == "bots.list" }))
        XCTAssertNotNil(send.p["op_id"]?.stringValue)
        XCTAssertFalse(send.p["op_id"]?.stringValue?.isEmpty ?? true)
        XCTAssertNil(list.p["op_id"])
        // Reply out of order; correlation must match each request id.
        try transport.push(
            ProtocolFrame.res(Res(id: list.id, r: ["bots": .array([])]))
        )
        try transport.push(
            ProtocolFrame.res(Res(id: send.id, r: ["job_id": .string("job_1")]))
        )
        let firstResult = try await first
        let secondResult = try await second
        XCTAssertEqual(firstResult["job_id"]?.stringValue, "job_1")
        XCTAssertNotNil(secondResult["bots"])

        // Errors surface with the stable code.
        async let failing: JSONObject = connection.request(method: "bots.get", params: ["bot_id": .string("x")])
        let errorSent = await server.waitForSent(5)
        let errorFrame = try XCTUnwrap(try? FrameCodec.decode(errorSent.last ?? ""))
        guard case .req(let errorReq) = errorFrame else {
            return XCTFail("expected req")
        }
        try transport.push(
            ProtocolFrame.res(
                Res(e: ErrorBody(code: "not_found", message: "bot not found"), id: errorReq.id)
            )
        )
        do {
            _ = try await failing
            XCTFail("expected error")
        } catch let rpc as ProtocolRPCError {
            XCTAssertEqual(rpc.code, "not_found")
            XCTAssertEqual(rpc.message, "bot not found")
        }
        await connection.close()
    }

    func testHostProfilesRejectUnsafeEndpoints() throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-profiles-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = directory.appendingPathComponent("profiles.json")
        let service = "bot.sevn.tests.\(UUID().uuidString)"
        let account = "acct"

        XCTAssertThrowsError(
            try HostProfiles.addLocal(
                name: "Bad",
                url: "ws://attacker.example/ws",
                token: "secret-token",
                hostID: account,
                keychainService: service
            )
        ) { error in
            XCTAssertEqual(error as? HostProfileError, .insecureURL("ws://attacker.example/ws"))
        }
        XCTAssertNil(KeychainStore.read(service: service, account: account))

        XCTAssertThrowsError(
            try HostProfiles.addLocal(
                name: "Malformed",
                url: "not a url",
                token: "secret-token",
                hostID: account,
                keychainService: service
            )
        ) { error in
            XCTAssertEqual(error as? HostProfileError, .invalidURL("not a url"))
        }

        let localRemote = HostProfile(
            hostID: "h1",
            name: "Remote as local",
            url: "wss://example.test/ws",
            tokenSource: .tokenFile(path: nil),
            kind: .local
        )
        XCTAssertThrowsError(try HostProfiles.save([localRemote], to: store)) { error in
            XCTAssertEqual(
                error as? HostProfileError,
                .kindMismatch("wss://example.test/ws")
            )
        }
        let remoteLoopback = HostProfile(
            hostID: "h2",
            name: "Loopback as remote",
            url: "wss://127.0.0.1:8787/ws",
            tokenSource: .tokenFile(path: nil),
            kind: .remote
        )
        XCTAssertThrowsError(try HostProfiles.save([remoteLoopback], to: store)) { error in
            XCTAssertEqual(
                error as? HostProfileError,
                .kindMismatch("wss://127.0.0.1:8787/ws")
            )
        }
        let insecureRemote = HostProfile(
            hostID: "h3",
            name: "Insecure remote",
            url: "ws://example.test/ws",
            tokenSource: .tokenFile(path: nil),
            kind: .remote
        )
        XCTAssertThrowsError(try HostProfiles.save([insecureRemote], to: store)) { error in
            XCTAssertEqual(
                error as? HostProfileError,
                .insecureURL("ws://example.test/ws")
            )
        }
        try Data("[{\"hostID\":\"bad\"}]".utf8).write(to: store)
        XCTAssertThrowsError(try HostProfiles.load(from: store))

        let remote = HostProfile(
            hostID: "h4",
            name: "Remote",
            url: "wss://example.test/ws",
            tokenSource: .tokenFile(path: nil),
            kind: .remote
        )
        let local = HostProfiles.localDefault()
        try HostProfiles.save([local, remote], to: store)
        XCTAssertEqual(try HostProfiles.load(from: store), [local, remote])
    }

    func testHostProfilesPropagateKeychainSaveFailure() {
        XCTAssertThrowsError(
            try HostProfiles.addLocal(
                name: "No Keychain",
                url: "ws://127.0.0.1:8787/ws",
                token: "secret-token",
                hostID: "no-keychain",
                keychainService: "bot.sevn.tests",
                saveToken: { _, _, _ in false }
            )
        ) { error in
            XCTAssertEqual(error as? HostProfileError, .keychainSaveFailed)
        }
    }

    func testEventLogAgentsByBotAreSortedWithoutCreatedAtColumn() throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let later = AgentRecord(
            bot_id: "bot_1",
            created_at: "2026-12-23T00:00:02+00:00",
            id: "agent_late",
            isolation: "shared",
            last_activity_at: "2026-12-23T00:00:02+00:00",
            runtime: "pydantic_ai",
            status: .idle,
            summary: "",
            thread_id: "thread_late",
            title: "Late"
        )
        let earlier = AgentRecord(
            bot_id: "bot_1",
            created_at: "2026-12-23T00:00:01+00:00",
            id: "agent_early",
            isolation: "shared",
            last_activity_at: "2026-12-23T00:00:01+00:00",
            runtime: "pydantic_ai",
            status: .idle,
            summary: "",
            thread_id: "thread_early",
            title: "Early"
        )
        try log.saveAgents([later, earlier])
        let sorted = try log.agents(botID: "bot_1")
        XCTAssertEqual(sorted.map(\.id), ["agent_early", "agent_late"])
    }

    func testWebSocketConnectionRejectsInvalidProfileBeforeTransport() async throws {
        let profile = HostProfile(
            hostID: "h1",
            name: "Insecure",
            url: "ws://attacker.example/ws",
            tokenSource: .tokenFile(path: nil),
            kind: .remote
        )
        let server = FakeServer()
        let connection = WebSocketConnection(
            profile: profile,
            transportFactory: server.make,
            reconnectBaseMillis: 1,
            reconnectMaxMillis: 5
        )
        do {
            try await connection.connect()
            XCTFail("expected invalid profile rejection")
        } catch let error as HostProfileError {
            XCTAssertEqual(error, .insecureURL("ws://attacker.example/ws"))
        }
        XCTAssertEqual(server.count, 0, "invalid profile must not open a transport")
    }

    func testSessionRestartsAfterStop() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let connection = FakeConnection(handler: snapshotHandler(bots: [bot]))
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        await session.stop()
        let stoppedStatus = await MainActor.run { session.status }
        XCTAssertEqual(stoppedStatus, .closed)
        try await session.start()
        await connection.emitEvent(seq: 1, kind: "system.ping", data: ["seq": .int(1)])
        let updated = await waitUntil { session.lastSeq == 1 }
        XCTAssertTrue(updated, "restarted session receives events again")
        await session.stop()
    }

    func testSessionRecoversAfterTransientInitialSyncFailure() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let failOnce = ResyncOnce()
        let base = snapshotHandler(bots: [bot])
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list", await failOnce.takeFirst() {
                throw ProtocolRPCError(code: "unavailable", message: "temporary snapshot failure")
            }
            return try await base(method, params)
        }
        do {
            try await session.start()
            XCTFail("expected initial sync failure")
        } catch {
            XCTAssertTrue(
                String(describing: error).contains("temporary snapshot failure"),
                String(describing: error)
            )
        }
        let reset = await MainActor.run {
            session.status == .closed
                && session.lastError?.contains("temporary snapshot failure") == true
        }
        XCTAssertTrue(reset, "failed initial sync must reset the session for retry and surface the error")
        try await session.start()
        let recovered = await waitUntil {
            session.status == .connected
                && session.bots.map(\.id) == [bot.id]
                && session.lastError == nil
        }
        XCTAssertTrue(recovered, "Start host must be able to retry after a transient initial sync failure")
        await session.stop()
    }

    func testSessionSurfacesTerminalReconnectStatusAndRecovers() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let connection = FakeConnection(handler: snapshotHandler())
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        let cases: [(ConnectionStatus, ConnectionError?, String)] = [
            (.unauthorized, nil, "unauthorized"),
            (.incompatible, nil, "incompatible"),
            (
                .configuration,
                .configuration("host token unavailable: /tmp/rotated-token"),
                "/tmp/rotated-token"
            ),
        ]
        for (terminal, detail, expected) in cases {
            try await session.start()
            await connection.setTerminalError(detail)
            await connection.emitStatus(terminal)
            let stopped = await waitUntil {
                session.status == .closed && session.lastError?.contains(expected) == true
            }
            XCTAssertTrue(stopped, "terminal \(terminal) must surface an error and reset the session")
            await connection.setTerminalError(nil)
            try await session.start()
            let recovered = await waitUntil {
                session.status == .connected && session.lastError == nil
            }
            XCTAssertTrue(recovered, "session must reconnect after terminal \(terminal)")
            await session.stop()
        }
    }

    func testSessionRecoversAfterUnauthorizedAndIncompatibleConnectErrors() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let connection = FakeConnection(handler: snapshotHandler(bots: [bot]))
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        for expected in [
            ConnectionError.unauthorized,
            ConnectionError.incompatible,
            ConnectionError.configuration("host token unavailable"),
        ] {
            await connection.failNextConnect(expected)
            do {
                try await session.start()
                XCTFail("expected \(expected)")
            } catch let error as ConnectionError {
                XCTAssertEqual(error, expected)
            }
        }
        try await session.start()
        let connected = await MainActor.run { session.status == .connected }
        XCTAssertTrue(connected)
        await connection.emitEvent(seq: 1, kind: "system.ping", data: [:])
        let updated = await waitUntil { session.lastSeq == 1 }
        XCTAssertTrue(updated)
        await session.stop()
    }

    func testEventsPersistedInGRDBAndDeduped() async throws {
        let path = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-events-\(UUID().uuidString).sqlite")
        defer { try? FileManager.default.removeItem(at: path) }
        let log = try EventLog(path: path)
        let inserted = try log.append(seq: 5, kind: "bot.updated", data: ["bot_id": .string("b1")])
        XCTAssertTrue(inserted)
        let duplicate = try log.append(seq: 5, kind: "bot.updated", data: ["bot_id": .string("b1")])
        XCTAssertFalse(duplicate)
        XCTAssertEqual(try log.lastSeq(), 5)
        XCTAssertEqual(try log.events().count, 1)
        XCTAssertEqual(try log.events().first?.kind, "bot.updated")
        XCTAssertEqual(try log.events().first?.data["bot_id"]?.stringValue, "b1")
    }

    func testUnauthorizedStopsRetry() async throws {
        let server = FakeServer()
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            token: "wrong",
            transportFactory: server.make,
            reconnectBaseMillis: 1,
            reconnectMaxMillis: 5
        )
        let task = Task { try await connection.connect() }
        let maybeTransport = await server.waitForTransport()
        let transport = try XCTUnwrap(maybeTransport)
        _ = await server.waitForSent(2)
        transport.fail(TransportClosed(code: 4001, reason: "unauthorized"))
        do {
            try await task.value
            XCTFail("expected unauthorized")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .unauthorized)
        }
        let status = await connection.status()
        XCTAssertEqual(status, .unauthorized)
        try await Task.sleep(nanoseconds: 30_000_000)
        XCTAssertEqual(server.count, 1, "unauthorized must not retry")
    }

    func testRetriesInitialConnectionUntilReachable() async throws {
        let server = FakeServer()
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            token: "t",
            transportFactory: server.make,
            reconnectBaseMillis: 5,
            reconnectMaxMillis: 10
        )
        let task = Task { try await connection.connect() }
        let firstMaybe = await server.waitForTransport()
        let first = try XCTUnwrap(firstMaybe)
        _ = await server.waitForSent(2)
        first.fail(TransportClosed(code: nil, reason: "connection refused"))
        let retried = await server.waitForCount(2)
        XCTAssertTrue(retried, "initial transport failure must retry")
        let secondMaybe = await server.waitForTransport()
        let second = try XCTUnwrap(secondMaybe)
        XCTAssertFalse(first === second)
        let sent = await server.waitForSent(2)
        XCTAssertEqual(sent.count, 2)
        try second.push(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        try await task.value
        let status = await connection.status()
        XCTAssertEqual(status, .connected)
        await connection.close()
    }

    func testCloseAfterAuthBeforeWelcomeRetriesInsteadOfHanging() async throws {
        let server = FakeServer(failFirstTransportAfterSendCount: 2)
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            token: "t",
            transportFactory: server.make,
            reconnectBaseMillis: 5,
            reconnectMaxMillis: 10
        )
        let task = Task { try await connection.connect() }
        let maybeFirst = await server.waitForTransport()
        let first = try XCTUnwrap(maybeFirst)
        _ = await server.waitForSent(2)
        first.fail(TransportClosed(code: nil, reason: "host closed before welcome"))

        let retried = await server.waitForCount(2)
        guard retried else {
            await connection.close()
            task.cancel()
            return XCTFail("handshake close before waitForWelcome must retry")
        }
        let maybeSecond = await server.latest
        let second = try XCTUnwrap(maybeSecond)
        _ = await server.waitForSent(2)
        try second.push(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        try await task.value
        let status = await connection.status()
        XCTAssertEqual(status, .connected)
        await connection.close()
    }

    func testFakeTransportReceiveAfterCloseFails() async {
        let transport = FakeTransport()
        await transport.close(code: 1000, reason: "closed")
        let failed = expectation(description: "receive after close fails")
        let receiver = Task {
            do {
                _ = try await transport.receive()
            } catch is TransportClosed {
                failed.fulfill()
            } catch {
                XCTFail("expected TransportClosed, got \(error)")
            }
        }
        await fulfillment(of: [failed], timeout: 2)
        receiver.cancel()
    }

    func testTokenProviderFailureIsTerminalConfigurationError() async throws {
        let server = FakeServer()
        let missingHome = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-missing-token-\(UUID().uuidString)", isDirectory: true)
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            tokenProvider: { try TokenFile.read(home: missingHome) },
            transportFactory: server.make,
            reconnectBaseMillis: 5,
            reconnectMaxMillis: 10,
            handshakeTimeout: .milliseconds(100),
            requestTimeout: .milliseconds(100)
        )
        do {
            try await connection.connect()
            XCTFail("expected configuration error")
        } catch let error as ConnectionError {
            guard case .configuration(let message) = error else {
                return XCTFail("expected configuration error, got \(error)")
            }
            XCTAssertTrue(message.contains("host token unavailable"), message)
        }
        let status = await connection.status()
        XCTAssertEqual(status, ConnectionStatus.configuration)
        let maybeTransport = await server.latest
        let transport = try XCTUnwrap(maybeTransport)
        XCTAssertTrue(transport.isClosed)
        XCTAssertEqual(server.count, 1, "configuration failure must not retry")
        await connection.close()
        let afterClose = await connection.status()
        XCTAssertEqual(afterClose, ConnectionStatus.closed)
    }

    func testCloseResetsConnectionStateForFreshReconnectTimeout() async throws {
        let server = FakeServer()
        let timeouts = TimeoutSequence([.seconds(2), .milliseconds(60)])
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            token: "t",
            transportFactory: server.make,
            reconnectBaseMillis: 5,
            reconnectMaxMillis: 10,
            handshakeTimeout: .milliseconds(60),
            requestTimeout: .milliseconds(60),
            handshakeTimeoutProvider: { timeouts.next() }
        )
        let initial = Task { try await connection.connect() }
        let maybeFirst = await server.waitForTransport()
        let first = try XCTUnwrap(maybeFirst)
        _ = await server.waitForSent(2)
        try first.push(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        try await initial.value
        await connection.close()

        let retry = Task { try await connection.connect() }
        let retried = await server.waitForCount(2)
        XCTAssertTrue(retried)
        let maybeSecond = await server.latest
        let second = try XCTUnwrap(maybeSecond)
        _ = await server.waitForSent(2)
        XCTAssertFalse(first === second)
        do {
            try await retry.value
            XCTFail("fresh reconnect without welcome must time out")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .timeout)
        }
        let status = await connection.status()
        XCTAssertEqual(status, .closed)
        XCTAssertEqual(server.count, 2, "timeout after close must terminate instead of retrying")
    }

    func testInitialHandshakeTimeoutFailsConnectAndClosesTransport() async throws {
        let server = FakeServer()
        let timeouts = TimeoutSequence([.milliseconds(60), .seconds(2)])
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            token: "t",
            transportFactory: server.make,
            reconnectBaseMillis: 5,
            reconnectMaxMillis: 10,
            handshakeTimeout: .milliseconds(60),
            requestTimeout: .milliseconds(60),
            handshakeTimeoutProvider: { timeouts.next() }
        )
        let task = Task { try await connection.connect() }
        let maybeTransport = await server.waitForTransport()
        let transport = try XCTUnwrap(maybeTransport)
        _ = await server.waitForSent(2)
        do {
            try await task.value
            XCTFail("expected welcome timeout")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .timeout)
        }
        XCTAssertTrue(transport.isClosed)
        let status = await connection.status()
        XCTAssertEqual(status, .closed)
        XCTAssertEqual(server.count, 1, "initial welcome timeout must surface instead of retrying forever")

        // A later connect gets a normal timeout and succeeds deterministically.
        let retry = Task { try await connection.connect() }
        let retried = await server.waitForCount(2)
        XCTAssertTrue(retried)
        let next = try XCTUnwrap(server.latest)
        _ = await server.waitForSent(2)
        try next.push(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        try await retry.value
        let connected = await connection.status()
        XCTAssertEqual(connected, .connected)
        await connection.close()
    }

    func testReconnectWelcomeTimeoutClosesTransportAndRetries() async throws {
        let server = FakeServer()
        let timeouts = TimeoutSequence([
            .seconds(2),
            .milliseconds(60),
            .seconds(2),
        ])
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            token: "t",
            transportFactory: server.make,
            reconnectBaseMillis: 5,
            reconnectMaxMillis: 10,
            handshakeTimeout: .milliseconds(60),
            requestTimeout: .milliseconds(60),
            handshakeTimeoutProvider: { timeouts.next() }
        )
        let initial = Task { try await connection.connect() }
        let maybeFirst = await server.waitForTransport()
        let first = try XCTUnwrap(maybeFirst)
        _ = await server.waitForSent(2)
        try first.push(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        try await initial.value

        first.fail(TransportClosed(code: nil, reason: "dropped"))
        let secondTransport = await server.waitForCount(2)
        XCTAssertTrue(secondTransport)
        let maybeSecond = await server.latest
        let second = try XCTUnwrap(maybeSecond)
        let retried = await server.waitForCount(3)
        guard retried else {
            await connection.close()
            return XCTFail("reconnect welcome timeout must close and retry transport")
        }
        XCTAssertTrue(second.isClosed)
        XCTAssertEqual(second.sentTexts().count, 2)
        let maybeThird = await server.latest
        let third = try XCTUnwrap(maybeThird)
        _ = await server.waitForSent(2)
        try third.push(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        let deadline = Date().addingTimeInterval(2)
        var reconnected = false
        while Date() < deadline {
            if await connection.status() == .connected {
                reconnected = true
                break
            }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        XCTAssertTrue(reconnected)
        await connection.close()
    }

    func testRequestTimeoutFailsPendingAndConnectionRemainsUsable() async throws {
        let server = FakeServer()
        let connection = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:8787/ws")!,
            token: "t",
            transportFactory: server.make,
            reconnectBaseMillis: 5,
            reconnectMaxMillis: 10,
            handshakeTimeout: .seconds(2),
            requestTimeout: .milliseconds(60),
            requestTimeoutProvider: { method in
                method == "bots.list" ? .milliseconds(60) : .seconds(5)
            }
        )
        let initial = Task { try await connection.connect() }
        let maybeTransport = await server.waitForTransport()
        let transport = try XCTUnwrap(maybeTransport)
        _ = await server.waitForSent(2)
        try transport.push(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        try await initial.value

        let timedOut = Task {
            try await connection.request(method: "bots.list", params: [:], opId: nil)
        }
        let sent = await server.waitForSent(3)
        XCTAssertEqual(sent.count, 3)
        do {
            _ = try await timedOut.value
            XCTFail("expected request timeout")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .timeout)
        }
        let status = await connection.status()
        XCTAssertEqual(status, .connected)

        let next = Task {
            try await connection.request(method: "bots.get", params: ["bot_id": .string("b1")], opId: nil)
        }
        let sentNext = await server.waitForSent(4)
        XCTAssertEqual(sentNext.count, 4)
        let frame = try FrameCodec.decode(sentNext[3])
        guard case .req(let req) = frame else {
            return XCTFail("expected request frame")
        }
        try transport.push(
            ProtocolFrame.res(Res(id: req.id, r: ["name": .string("Alpha")]))
        )
        let result = try await next.value
        XCTAssertEqual(result["name"]?.stringValue, "Alpha")
        await connection.close()
    }

    func testReopenRendersFromLogThenSyncs() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        try log.saveBots([bot])
        try log.append(seq: 7, kind: "system.ping", data: ["seq": .int(7)])
        // A new EventLog instance reopening the same database renders from the log.
        let reopened = try EventLog(directory: directory, hostID: "test")
        let base = snapshotHandler(bots: [bot], hostSeq: 8)
        let connection = FakeConnection()
        await connection.setHandler { method, params in
            if method == "sync.since" {
                Task {
                    try? await Task.sleep(nanoseconds: 5_000_000)
                    await connection.emitEvent(seq: 8, kind: "system.ping", data: ["seq": .int(8)])
                }
            }
            return try await base(method, params)
        }
        let session = await MainActor.run { Session(connection: connection, eventLog: reopened) }
        await MainActor.run {
            XCTAssertEqual(session.bots.map(\.id), ["bot_1"])
            XCTAssertEqual(session.lastSeq, 7)
        }
        try await session.start()
        let syncRequests = await connection.requests.filter { $0.method == "sync.since" }
        XCTAssertEqual(syncRequests.first?.params["seq"]?.intValue, 7)
        let events = try EventLog(directory: directory, hostID: "test").events()
        XCTAssertEqual(events.map(\.seq), [7, 8])
        let storedSeq = await connection.lastSeqValue
        XCTAssertEqual(storedSeq, 8)
        await session.stop()
    }

    func testResyncRequiredReloadsSnapshots() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let oldBot = sampleBot(name: "Old")
        try log.saveBots([oldBot])
        try log.append(seq: 2, kind: "system.ping", data: [:])
        let newBot = sampleBot(name: "New")
        let syncSeqs = SyncSequence()
        let (session, _) = await makeTestSession(
            log: log,
            handler: { method, params in
                if method == "sync.since" {
                    let seq = params["seq"]?.intValue ?? 0
                    return try await syncSeqs.handle(seq: seq)
                }
                if method == "bots.list" {
                    return encodedObject(BotsListResult(bots: [newBot]))
                }
                if method == "agents.list" {
                    return encodedObject(AgentsListResult(agents: []))
                }
                if method == "messages.list" {
                    return encodedObject(MessagesListResult(messages: [], next_cursor: nil))
                }
                if method == "pending.list" {
                    return encodedObject(PendingListResult(pending: []))
                }
                if method == "system.info" {
                    throw ProtocolRPCError(code: "forbidden", message: "skip")
                }
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        )
        try await session.start()
        let seqs = await syncSeqs.values()
        XCTAssertEqual(seqs, [2, 4], "resync starts again from min_seq - 1")
        await MainActor.run {
            XCTAssertEqual(session.bots.first?.name, "New")
            XCTAssertEqual(session.lastSeq, 4)
        }
        let events = try log.events()
        XCTAssertTrue(events.isEmpty, "resync clears the stale durable log")
        await session.stop()
    }

    func testSnapshotLoadKeepsPreSnapshotCursorWithLiveEvent() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let old = sampleMessage(id: "msg_old", text: "cached")
        try log.saveBots([bot])
        try log.append(seq: 7, kind: "system.ping", data: ["seq": .int(7)])
        let base = snapshotHandler(bots: [bot], agents: [agent], messages: [old], hostSeq: 101)
        let liveGate = ResyncOnce()
        let connection = FakeConnection(welcomeHostSeq: 101)
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" {
                if await liveGate.takeFirst() {
                    await connection.emitEvent(seq: 101, kind: "system.ping", data: ["seq": .int(101)])
                    try? await Task.sleep(nanoseconds: 20_000_000)
                }
                return encodedObject(BotsListResult(bots: [bot]))
            }
            if method == "sync.since" {
                let seq = params["seq"]?.intValue ?? -1
                if seq == 7 {
                    for eventSeq in 8...100 {
                        await connection.emitEvent(
                            seq: eventSeq,
                            kind: "system.ping",
                            data: ["seq": .int(eventSeq)]
                        )
                    }
                    try? await Task.sleep(nanoseconds: 5_000_000)
                }
                return encodedObject(SyncSinceResult(host_seq: 101, more: false, next_seq: 101))
            }
            return try await base(method, params)
        }
        try await session.start()
        let syncSeqs = await connection.requests
            .filter { $0.method == "sync.since" }
            .map { $0.params["seq"]?.intValue }
        XCTAssertEqual(syncSeqs, [7], "live event during snapshot load must not skip backlog")
        let events = try log.events().map(\.seq)
        XCTAssertEqual(events, [7] + Array(8...101))
        let seq = await MainActor.run { session.lastSeq }
        XCTAssertEqual(seq, 101)
        let storedSeq = await connection.lastSeqValue
        XCTAssertEqual(storedSeq, 101)
        await session.stop()
    }

    func testTransportLossMidReplayAbortsBarrierAndResyncsOnReconnect() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let replayGate = ResyncOnce()
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                return encodedObject(MessagesListResult(messages: [], next_cursor: nil))
            }
            if method == "pending.list" { return encodedObject(PendingListResult(pending: [])) }
            if method == "sync.since" {
                if await replayGate.takeFirst() {
                    await connection.emitEvent(seq: 1, kind: "system.ping", data: [:])
                    try? await Task.sleep(nanoseconds: 5_000_000)
                    return encodedObject(SyncSinceResult(host_seq: 3, more: false, next_seq: 3))
                }
                for seq in 1...3 {
                    await connection.emitEvent(seq: seq, kind: "system.ping", data: [:])
                }
                try? await Task.sleep(nanoseconds: 5_000_000)
                return encodedObject(SyncSinceResult(host_seq: 3, more: false, next_seq: 3))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        let startTask = Task { () -> Bool in
            do {
                try await session.start()
                return true
            } catch {
                return false
            }
        }
        let syncing = await waitForSyncRequest(connection)
        XCTAssertTrue(syncing)
        try? await Task.sleep(nanoseconds: 30_000_000)
        await connection.emitStatus(.reconnecting)
        let started = await startTask.value
        XCTAssertFalse(started, "transport loss must abort the pending replay barrier")
        let abortedSeq = await MainActor.run { session.lastSeq }
        XCTAssertEqual(abortedSeq, 0)

        await connection.emitStatus(.connected)
        await connection.emit(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 3, proto: 1)))
        let recovered = await waitUntil {
            session.lastSeq == 3 && session.status == .connected
        }
        XCTAssertTrue(recovered, "reconnected welcome must trigger a fresh refresh and sync")
        XCTAssertEqual(try log.events().map(\.seq), [1, 2, 3])
        let syncStarts = await connection.requests
            .filter { $0.method == "sync.since" }
            .compactMap { $0.params["seq"]?.intValue }
        XCTAssertEqual(syncStarts, [0, 0])
        await session.stop()
    }

    func testSyncAbortStartErrorIsRecoverable() {
        let aborted = SyncAbortedError(reason: "transport error")
        XCTAssertNil(
            SyncAbortedError.startErrorMessage(for: aborted),
            "recoverable reconnect aborts must not leave a raw error banner"
        )
        let fatal = ProtocolRPCError(code: "unavailable", message: "host unavailable")
        XCTAssertEqual(SyncAbortedError.startErrorMessage(for: fatal), String(describing: fatal))
    }

    func testTransportFailureDuringInitialSnapshotReconnectKeepsLiveSession() async throws {
        let cases: [(failure: Error, transitions: Bool)] = [
            (TransportClosed(code: nil, reason: "socket dropped"), false),
            (ConnectionError.notConnected, true),
            (ConnectionError.transport("send failed"), false),
        ]
        for testCase in cases {
            let failure = testCase.failure
            let (log, directory) = try temporaryEventLog()
            defer { try? FileManager.default.removeItem(at: directory) }
            let bot = sampleBot()
            let base = snapshotHandler(bots: [bot])
            let failOnce = ResyncOnce()
            let connection = FakeConnection()
            let session = await MainActor.run { Session(connection: connection, eventLog: log) }
            await connection.setHandler { method, params in
                if method == "bots.list", await failOnce.takeFirst() {
                    if testCase.transitions {
                        await connection.emitStatus(.reconnecting)
                        let deadline = Date().addingTimeInterval(1)
                        while Date() < deadline {
                            let reconnecting = await MainActor.run {
                                session.status == .reconnecting
                            }
                            if reconnecting { break }
                            try? await Task.sleep(nanoseconds: 5_000_000)
                        }
                    }
                    throw failure
                }
                return try await base(method, params)
            }
            let startTask = Task { () -> Error? in
                do {
                    try await session.start()
                    return nil
                } catch {
                    return error
                }
            }
            let thrown = await startTask.value
            XCTAssertTrue(
                thrown is SyncAbortedError,
                "reconnect transport failure must be a recoverable sync abort: \(String(describing: thrown))"
            )
            let statusAfterFailure = await MainActor.run { session.status }
            XCTAssertEqual(
                statusAfterFailure,
                testCase.transitions ? .reconnecting : .connected,
                "live reconnect loop must survive \(failure)"
            )
            if testCase.transitions {
                await connection.emitStatus(.connected)
            }
            await connection.emit(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
            let recovered = await waitUntil {
                session.status == .connected && session.bots.map(\.id) == [bot.id]
            }
            XCTAssertTrue(recovered, "next welcome must refresh after \(failure)")
            await session.stop()
        }
    }

    func testCancelledStartCleansUpPendingWelcomeWaiterAndRetries() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let connection = FakeConnection(
            welcomeHostSeq: 0,
            welcomeOnConnect: false,
            handler: snapshotHandler()
        )
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        let startTask = Task { () -> Bool in
            do {
                try await session.start()
                return true
            } catch {
                return false
            }
        }
        let deadline = Date().addingTimeInterval(2)
        var connected = false
        while Date() < deadline {
            if await connection.connectCount >= 1 {
                connected = true
                break
            }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        XCTAssertTrue(connected)
        try? await Task.sleep(nanoseconds: 20_000_000)
        startTask.cancel()
        let started = await startTask.value
        XCTAssertFalse(started)
        let stoppedStatus = await MainActor.run { session.status }
        XCTAssertEqual(stoppedStatus, .closed)

        let retry = Task { () -> Bool in
            do {
                try await session.start()
                return true
            } catch {
                return false
            }
        }
        let retryDeadline = Date().addingTimeInterval(2)
        var reconnected = false
        while Date() < retryDeadline {
            if await connection.connectCount >= 2 {
                reconnected = true
                break
            }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        XCTAssertTrue(reconnected)
        await connection.emit(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        let retried = await retry.value
        XCTAssertTrue(retried)
        await session.stop()
    }

    func testStopResumesPendingFirstWelcomeWaiter() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let connection = FakeConnection(
            welcomeHostSeq: 0,
            welcomeOnConnect: false,
            handler: snapshotHandler()
        )
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        let startTask = Task { try await session.start() }
        let deadline = Date().addingTimeInterval(2)
        var connected = false
        while Date() < deadline {
            if await connection.connectCount >= 1 {
                connected = true
                break
            }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        XCTAssertTrue(connected)
        try? await Task.sleep(nanoseconds: 20_000_000)
        await session.stop()
        do {
            try await startTask.value
            XCTFail("stopped session must not stay awaiting first welcome")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .closed)
        }
    }

    func testStopDuringReplayBarrierUnwindsAndRestartSyncs() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let replayGate = ResyncOnce()
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                return encodedObject(MessagesListResult(messages: [], next_cursor: nil))
            }
            if method == "pending.list" { return encodedObject(PendingListResult(pending: [])) }
            if method == "sync.since" {
                if await replayGate.takeFirst() {
                    await connection.emitEvent(seq: 1, kind: "system.ping", data: [:])
                    try? await Task.sleep(nanoseconds: 5_000_000)
                    return encodedObject(SyncSinceResult(host_seq: 3, more: false, next_seq: 3))
                }
                for seq in 1...3 {
                    await connection.emitEvent(seq: seq, kind: "system.ping", data: [:])
                }
                try? await Task.sleep(nanoseconds: 5_000_000)
                return encodedObject(SyncSinceResult(host_seq: 3, more: false, next_seq: 3))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        let startTask = Task { () -> Bool in
            do {
                try await session.start()
                return true
            } catch {
                return false
            }
        }
        let syncing = await waitForSyncRequest(connection)
        XCTAssertTrue(syncing)
        try? await Task.sleep(nanoseconds: 30_000_000)
        await session.stop()
        let started = await startTask.value
        XCTAssertFalse(started, "stop must abort the replay barrier")

        try await session.start()
        let restarted = await waitUntil { session.lastSeq == 3 }
        XCTAssertTrue(restarted)
        XCTAssertEqual(try log.events().map(\.seq), [1, 2, 3])
        await session.stop()
    }

    func testNewWelcomeDuringReplayAbortsBarrierAndRefreshes() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let replayGate = ResyncOnce()
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                return encodedObject(MessagesListResult(messages: [], next_cursor: nil))
            }
            if method == "pending.list" { return encodedObject(PendingListResult(pending: [])) }
            if method == "sync.since" {
                if await replayGate.takeFirst() {
                    await connection.emitEvent(seq: 1, kind: "system.ping", data: [:])
                    try? await Task.sleep(nanoseconds: 5_000_000)
                    return encodedObject(SyncSinceResult(host_seq: 3, more: false, next_seq: 3))
                }
                for seq in 1...3 {
                    await connection.emitEvent(seq: seq, kind: "system.ping", data: [:])
                }
                try? await Task.sleep(nanoseconds: 5_000_000)
                return encodedObject(SyncSinceResult(host_seq: 3, more: false, next_seq: 3))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        let startTask = Task { () -> Bool in
            do {
                try await session.start()
                return true
            } catch {
                return false
            }
        }
        let syncing = await waitForSyncRequest(connection)
        XCTAssertTrue(syncing)
        try? await Task.sleep(nanoseconds: 30_000_000)
        await connection.emit(ProtocolFrame.welcome(Welcome(caps: [], host_seq: 3, proto: 1)))
        let started = await startTask.value
        XCTAssertFalse(started, "new welcome must abort the in-flight replay barrier")
        let recovered = await waitUntil { session.lastSeq == 3 }
        XCTAssertTrue(recovered)
        XCTAssertEqual(try log.events().map(\.seq), [1, 2, 3])
        await session.stop()
    }

    func testCancelledSyncAbortsReplayBarrierAndAllowsManualRefresh() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let replayGate = ResyncOnce()
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                return encodedObject(MessagesListResult(messages: [], next_cursor: nil))
            }
            if method == "pending.list" { return encodedObject(PendingListResult(pending: [])) }
            if method == "sync.since" {
                if await replayGate.takeFirst() {
                    await connection.emitEvent(seq: 1, kind: "system.ping", data: [:])
                    try? await Task.sleep(nanoseconds: 5_000_000)
                    return encodedObject(SyncSinceResult(host_seq: 3, more: false, next_seq: 3))
                }
                for seq in 1...3 {
                    await connection.emitEvent(seq: seq, kind: "system.ping", data: [:])
                }
                try? await Task.sleep(nanoseconds: 5_000_000)
                return encodedObject(SyncSinceResult(host_seq: 3, more: false, next_seq: 3))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        let startTask = Task { () -> Bool in
            do {
                try await session.start()
                return true
            } catch {
                return false
            }
        }
        let syncing = await waitForSyncRequest(connection)
        XCTAssertTrue(syncing)
        try? await Task.sleep(nanoseconds: 30_000_000)
        startTask.cancel()
        let started = await startTask.value
        XCTAssertFalse(started, "task cancellation must abort the replay barrier")
        try await session.refreshAndSync()
        let refreshed = await waitUntil { session.lastSeq == 3 }
        XCTAssertTrue(refreshed)
        XCTAssertEqual(try log.events().map(\.seq), [1, 2, 3])
        await session.stop()
    }

    func testSnapshotPersistenceFailureSurfacesAndRecovers() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-snapshot-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer {
            try? FileManager.default.setAttributes(
                [.posixPermissions: 0o700],
                ofItemAtPath: directory.path
            )
            try? FileManager.default.removeItem(at: directory)
        }
        let log = try EventLog(directory: directory, hostID: "test")
        let bot = sampleBot()
        let agent = sampleAgent()
        let connection = FakeConnection(handler: snapshotHandler(bots: [bot], agents: [agent]))
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o500],
            ofItemAtPath: directory.path
        )
        do {
            try await session.start()
            XCTFail("expected snapshot persistence failure")
        } catch {}
        let failed = await MainActor.run {
            session.status == .closed && session.lastError != nil
        }
        XCTAssertTrue(failed, "snapshot write failure must surface an error and reset for retry")

        try FileManager.default.setAttributes(
            [.posixPermissions: 0o700],
            ofItemAtPath: directory.path
        )
        try await session.start()
        let recovered = await waitUntil {
            session.status == .connected && session.lastError == nil
        }
        XCTAssertTrue(recovered, "retry must succeed after storage recovers")
        let reloaded = try EventLog(directory: directory, hostID: "test")
        XCTAssertEqual(try reloaded.bots().map(\.id), [bot.id])
        XCTAssertEqual(try reloaded.agents(botID: bot.id).map(\.id), [agent.id])
        await session.stop()
    }

    func testPersistenceFailurePreservesCursorAndRecoversByReplay() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-persist-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer {
            try? FileManager.default.setAttributes(
                [.posixPermissions: 0o700],
                ofItemAtPath: directory.path
            )
            try? FileManager.default.removeItem(at: directory)
        }
        let log = try EventLog(path: directory.appendingPathComponent("events.sqlite"))
        let bot = sampleBot()
        let agent = sampleAgent()
        let recoveryGate = ResyncOnce()
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                return encodedObject(MessagesListResult(messages: [], next_cursor: nil))
            }
            if method == "pending.list" { return encodedObject(PendingListResult(pending: [])) }
            if method == "sync.since" {
                if await recoveryGate.takeFirst() {
                    return encodedObject(SyncSinceResult(host_seq: 0, more: false, next_seq: 0))
                }
                await connection.emitEvent(seq: 1, kind: "system.ping", data: ["seq": .int(1)])
                try? await Task.sleep(nanoseconds: 5_000_000)
                return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        try await session.start()
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o500],
            ofItemAtPath: directory.path
        )
        await connection.emitEvent(seq: 1, kind: "system.ping", data: ["seq": .int(1)])
        let failed = await waitUntil {
            session.lastError?.contains("Could not save event 1") == true
        }
        XCTAssertTrue(failed, "append failure must be surfaced")
        let cursorAfterFailure = await MainActor.run { session.lastSeq }
        XCTAssertEqual(cursorAfterFailure, 0, "failed append must not advance the sync cursor")
        XCTAssertTrue(try log.events().isEmpty)

        // A later live event must not jump over the failed sequence while storage is broken.
        await connection.emitEvent(seq: 2, kind: "system.ping", data: ["seq": .int(2)])
        try? await Task.sleep(nanoseconds: 30_000_000)
        let cursorAfterLaterEvent = await MainActor.run { session.lastSeq }
        XCTAssertEqual(cursorAfterLaterEvent, 0)

        try FileManager.default.setAttributes(
            [.posixPermissions: 0o700],
            ofItemAtPath: directory.path
        )
        let recovered = await waitUntil(timeout: 5) {
            session.lastSeq == 1 && session.lastError == nil
        }
        XCTAssertTrue(recovered, "recovery must replay failed event before advancing cursor")
        XCTAssertEqual(try log.events().map(\.seq), [1])
        await session.stop()
    }

    func testEndEventBufferingKeepsLiveEventsOrderedDuringAsyncFlush() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let oldPending = samplePending(id: "pending_old", name: "old")
        let newPending = samplePending(id: "pending_new", name: "new")
        let pendingCalls = CallCounter()
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                return encodedObject(MessagesListResult(messages: [], next_cursor: nil))
            }
            if method == "pending.list" {
                switch await pendingCalls.next() {
                case 1:
                    return encodedObject(PendingListResult(pending: []))
                case 2:
                    await connection.emitEvent(
                        seq: 2,
                        kind: "pending.created",
                        data: ["pending_id": .string(newPending.id)]
                    )
                    try? await Task.sleep(nanoseconds: 30_000_000)
                    return encodedObject(PendingListResult(pending: [oldPending]))
                default:
                    return encodedObject(PendingListResult(pending: [newPending]))
                }
            }
            if method == "sync.since" {
                await connection.emitEvent(
                    seq: 1,
                    kind: "pending.created",
                    data: ["pending_id": .string(oldPending.id)]
                )
                try? await Task.sleep(nanoseconds: 5_000_000)
                return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        try await session.start()
        let converged = await waitUntil {
            session.pending.map(\.id) == [newPending.id] && session.lastSeq == 2
        }
        XCTAssertTrue(converged, "live event during async flush must apply after older buffered event")
        let finalPending = await MainActor.run { session.pending.map(\.id) }
        XCTAssertEqual(finalPending, [newPending.id])
        XCTAssertEqual(try log.events().map(\.seq), [1, 2])
        await session.stop()
    }

    func testReplayWaitTimesOutAndSessionCanStartAgain() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let base = snapshotHandler(bots: [bot])
        let once = ResyncOnce()
        let connection = FakeConnection()
        let session = await MainActor.run {
            Session(
                connection: connection,
                eventLog: log,
                replayTimeout: .milliseconds(120)
            )
        }
        await connection.setHandler { method, params in
            if method == "sync.since" {
                if await once.takeFirst() {
                    return encodedObject(
                        SyncSinceResult(host_seq: 1, more: false, next_seq: 1)
                    )
                }
                await connection.emitEvent(seq: 1, kind: "system.ping", data: ["seq": .int(1)])
                return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
            }
            return try await base(method, params)
        }
        let started = Date()
        do {
            try await session.start()
            XCTFail("missing replay frame must time out")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .timeout)
        }
        XCTAssertLessThan(
            Date().timeIntervalSince(started),
            2,
            "replay timeout must bound start()"
        )
        try await session.start()
        let replayed = await waitUntil { session.lastSeq == 1 }
        XCTAssertTrue(replayed, "a later start must sync again after the timeout")
        XCTAssertEqual(try log.events().map(\.seq), [1])
        await session.stop()
    }

    func testReplayFramesAfterSyncResponseApplyInOrder() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot(name: "Snapshot")
        let agent = sampleAgent()
        try log.append(seq: 7, kind: "system.ping", data: [:])
        let base = snapshotHandler(bots: [bot], agents: [agent], hostSeq: 102)
        let liveGate = ResyncOnce()
        let connection = FakeConnection(welcomeHostSeq: 102)
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" {
                if await liveGate.takeFirst() {
                    await connection.emitEvent(seq: 102, kind: "system.ping", data: [:])
                    try? await Task.sleep(nanoseconds: 20_000_000)
                }
                return encodedObject(BotsListResult(bots: [bot]))
            }
            if method == "sync.since" {
                let seq = params["seq"]?.intValue ?? -1
                XCTAssertEqual(seq, 7)
                Task {
                    try? await Task.sleep(nanoseconds: 5_000_000)
                    for eventSeq in 8...101 {
                        if eventSeq == 50 {
                            await connection.emitEvent(
                                seq: 50,
                                kind: "bot.updated",
                                data: ["bot_id": .string("bot_1"), "name": .string("Replayed")]
                            )
                        } else {
                            await connection.emitEvent(seq: eventSeq, kind: "system.ping", data: [:])
                        }
                    }
                }
                return encodedObject(SyncSinceResult(host_seq: 102, more: false, next_seq: 102))
            }
            return try await base(method, params)
        }
        try await session.start()
        let name = await MainActor.run { session.bots.first?.name }
        XCTAssertEqual(name, "Replayed", "replay frames after the sync response apply in seq order")
        XCTAssertEqual(try log.events().map(\.seq), [7] + Array(8...102))
        await session.stop()
    }

    func testSnapshotLoadKeepsLiveEventThatArrivesDuringLoad() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let oldMessage = sampleMessage(id: "msg_old", text: "old")
        let newMessage = sampleMessage(id: "msg_new", role: "assistant", text: "new")
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" {
                return encodedObject(BotsListResult(bots: [bot]))
            }
            if method == "agents.list" {
                return encodedObject(AgentsListResult(agents: [agent]))
            }
            if method == "messages.list" {
                if params["cursor"]?.stringValue == nil {
                    await connection.emitEvent(
                        seq: 1,
                        kind: "message.created",
                        data: [
                            "message_id": .string(newMessage.id),
                            "thread_id": .string(newMessage.thread_id),
                            "turn_id": .string(newMessage.turn_id),
                            "agent_id": .string(newMessage.agent_id),
                            "role": .string(newMessage.role),
                            "parts": .array([.object(["type": .string("text"), "text": .string("new")])]),
                        ]
                    )
                    try? await Task.sleep(nanoseconds: 20_000_000)
                    return encodedObject(MessagesListResult(messages: [oldMessage], next_cursor: nil))
                }
                return encodedObject(MessagesListResult(messages: [], next_cursor: nil))
            }
            if method == "pending.list" {
                return encodedObject(PendingListResult(pending: []))
            }
            if method == "sync.since" {
                return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
            }
            if method == "system.info" {
                throw ProtocolRPCError(code: "forbidden", message: "skip")
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        try await session.start()
        let ids = await MainActor.run { session.messages(forBot: "bot_1").map(\.id) }
        XCTAssertTrue(ids.contains("msg_new"), "live event arriving during snapshot load must survive: \(ids)")
        XCTAssertTrue(ids.contains("msg_old"))
        XCTAssertEqual(try log.events().map(\.seq), [1])
        await session.stop()
    }

    func testSnapshotReloadFollowsMessagePagination() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let newest = sampleMessage(id: "msg_3", text: "three", createdAt: "2026-12-23T00:00:03+00:00")
        let middle = sampleMessage(id: "msg_2", text: "two", createdAt: "2026-12-23T00:00:02+00:00")
        let oldest = sampleMessage(id: "msg_1", text: "one", createdAt: "2026-12-23T00:00:01+00:00")
        let connection = FakeConnection()
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                if params["cursor"]?.stringValue == nil {
                    return encodedObject(MessagesListResult(messages: [newest, middle], next_cursor: "c2"))
                }
                if params["cursor"]?.stringValue == "c2" {
                    return encodedObject(MessagesListResult(messages: [oldest], next_cursor: nil))
                }
                throw ProtocolRPCError(code: "invalid_params", message: "unknown cursor")
            }
            if method == "pending.list" { return encodedObject(PendingListResult(pending: [])) }
            if method == "sync.since" {
                return encodedObject(SyncSinceResult(host_seq: 0, more: false, next_seq: 0))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        let ids = await MainActor.run { session.messages(forBot: "bot_1").map(\.id) }
        XCTAssertEqual(ids, ["msg_1", "msg_2", "msg_3"])
        XCTAssertEqual(try log.messages().map(\.id).sorted(), ["msg_1", "msg_2", "msg_3"])
        let cursors = await connection.requests.filter { $0.method == "messages.list" }
            .map { $0.params["cursor"]?.stringValue }
        XCTAssertEqual(cursors, [nil, "c2"])
        await session.stop()
    }

    func testHostSequenceResetClearsStaleLog() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        try log.saveBots([bot])
        try log.append(seq: 5, kind: "system.ping", data: [:])
        let newMessage = sampleMessage(id: "msg_new", role: "assistant", text: "fresh")
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                return encodedObject(MessagesListResult(messages: [], next_cursor: nil))
            }
            if method == "pending.list" { return encodedObject(PendingListResult(pending: [])) }
            if method == "sync.since" {
                let seq = params["seq"]?.intValue ?? -1
                if seq == 5 {
                    return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
                }
                if seq == 0 {
                    await connection.emitEvent(
                        seq: 1,
                        kind: "message.created",
                        data: [
                            "message_id": .string(newMessage.id),
                            "thread_id": .string(newMessage.thread_id),
                            "turn_id": .string(newMessage.turn_id),
                            "agent_id": .string(newMessage.agent_id),
                            "role": .string(newMessage.role),
                            "parts": .array([.object(["type": .string("text"), "text": .string("fresh")])]),
                        ]
                    )
                    try? await Task.sleep(nanoseconds: 20_000_000)
                    return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
                }
                return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        try await session.start()
        let fresh = await waitUntil { session.lastSeq == 1 }
        XCTAssertTrue(fresh)
        let events = try log.events()
        XCTAssertEqual(events.map(\.seq), [1], "old seq 5 must be cleared after host reset")
        let ids = await MainActor.run { session.messages(forBot: "bot_1").map(\.id) }
        XCTAssertEqual(ids, ["msg_new"])
        let resetSeq = await connection.lastSeqValue
        XCTAssertEqual(resetSeq, 1)
        await session.stop()
    }

    func testTurnStartedUpdatesAgentStatus() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent(status: .idle)
        let connection = FakeConnection(handler: snapshotHandler(bots: [bot], agents: [agent]))
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        await connection.emitEvent(
            seq: 1,
            kind: "turn.started",
            data: [
                "turn_id": .string("turn_1"),
                "agent_id": .string("agent_1"),
                "status": .string("running"),
            ]
        )
        let updated = await waitUntil {
            session.lastSeq == 1 && session.agents(forBot: "bot_1").first?.status == .running
        }
        XCTAssertTrue(updated)
        let persisted = try log.agents(botID: "bot_1").first
        XCTAssertEqual(persisted?.status, .running)
        await session.stop()
    }

    func testLiveAssistantMessageResolvesAuthorFromAgent() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent(id: "agent_1", botID: "bot_1")
        let connection = FakeConnection(handler: snapshotHandler(bots: [bot], agents: [agent]))
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        await connection.emitEvent(
            seq: 1,
            kind: "message.created",
            data: [
                "message_id": .string("msg_live_author"),
                "thread_id": .string("thread_1"),
                "turn_id": .string("turn_1"),
                "agent_id": .string("agent_1"),
                "role": .string("assistant"),
                "parts": .array([.object(["type": .string("text"), "text": .string("hello")])]),
            ]
        )
        let updated = await waitUntil { session.lastSeq == 1 }
        XCTAssertTrue(updated)
        let messages = await MainActor.run { session.messages(forBot: "bot_1") }
        XCTAssertEqual(messages.map(\.id), ["msg_live_author"])
        XCTAssertEqual(messages.first?.author, "bot_1")
        XCTAssertEqual(try log.messages().first?.author, "bot_1")
        await session.stop()
    }

    func testLiveMessageStampedAfterHistory() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let old = sampleMessage(
            id: "msg_old",
            text: "history",
            createdAt: "2020-01-01T00:00:00.000000Z"
        )
        let connection = FakeConnection(handler: snapshotHandler(
            bots: [bot],
            agents: [agent],
            messages: [old]
        ))
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        await connection.emitEvent(
            seq: 1,
            kind: "message.created",
            data: [
                "message_id": .string("msg_live_1"),
                "thread_id": .string("thread_1"),
                "turn_id": .string("turn_1"),
                "agent_id": .string("agent_1"),
                "role": .string("assistant"),
                "parts": .array([.object(["type": .string("text"), "text": .string("first")])]),
            ]
        )
        await connection.emitEvent(
            seq: 2,
            kind: "message.created",
            data: [
                "message_id": .string("msg_live_2"),
                "thread_id": .string("thread_1"),
                "turn_id": .string("turn_1"),
                "agent_id": .string("agent_1"),
                "role": .string("assistant"),
                "parts": .array([.object(["type": .string("text"), "text": .string("second")])]),
            ]
        )
        let updated = await waitUntil { session.lastSeq == 2 }
        XCTAssertTrue(updated)
        let messages = await MainActor.run { session.messages(forBot: "bot_1") }
        XCTAssertEqual(messages.map(\.id), ["msg_old", "msg_live_1", "msg_live_2"])
        let first = try XCTUnwrap(messages.first { $0.id == "msg_live_1" })
        let second = try XCTUnwrap(messages.first { $0.id == "msg_live_2" })
        XCTAssertFalse(first.created_at.isEmpty)
        XCTAssertLessThan(first.created_at, second.created_at)
        await session.stop()
    }

    func testSnapshotReloadRebuildsSurfacesAfterResync() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let state: [JSONObject] = [
            [
                "version": .string("v0.9"),
                "updateComponents": .object([
                    "surfaceId": .string("surface_1"),
                    "components": .array([]),
                ]),
            ],
        ]
        let raw = JSONValue.array(state.map { .object($0) }).canonicalString
        let message = MessageRecord(
            agent_id: "agent_1",
            author: "bot_1",
            created_at: "2026-12-23T00:00:02+00:00",
            id: "msg_surface",
            parts: [["type": "ui_surface", "surface_id": "surface_1", "messages": raw]],
            role: "assistant",
            thread_id: "thread_1",
            turn_id: "turn_1"
        )
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        let resyncGate = ResyncOnce()
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                return encodedObject(MessagesListResult(messages: [message], next_cursor: nil))
            }
            if method == "pending.list" { return encodedObject(PendingListResult(pending: [])) }
            if method == "sync.since" {
                if await resyncGate.takeFirst() {
                    throw ProtocolRPCError(
                        code: "resync_required",
                        message: "cursor pruned",
                        data: ["min_seq": .int(1)]
                    )
                }
                Task {
                    try? await Task.sleep(nanoseconds: 5_000_000)
                    await connection.emitEvent(seq: 1, kind: "system.ping", data: [:])
                }
                return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        try await session.start()
        let surfaces = await MainActor.run { session.surfaces["surface_1"] }
        XCTAssertEqual(surfaces?.count, 1)
        XCTAssertEqual(try log.surfaces()["surface_1"]?.count, 1)
        await session.stop()
    }

    func testLiveEventDuringSyncDoesNotResetLog() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        try log.saveBots([bot])
        try log.append(seq: 5, kind: "system.ping", data: [:])
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                return encodedObject(MessagesListResult(messages: [], next_cursor: nil))
            }
            if method == "pending.list" { return encodedObject(PendingListResult(pending: [])) }
            if method == "sync.since" {
                let seq = params["seq"]?.intValue ?? -1
                if seq == 5 {
                    await connection.emitEvent(seq: 6, kind: "system.ping", data: [:])
                    try? await Task.sleep(nanoseconds: 30_000_000)
                    return encodedObject(SyncSinceResult(host_seq: 5, more: false, next_seq: 6))
                }
                return encodedObject(SyncSinceResult(host_seq: 4, more: false, next_seq: 4))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        try await session.start()
        let calls = await connection.requests.filter { $0.method == "sync.since" }
        XCTAssertEqual(calls.count, 1, "a live event ahead of host_seq is not a host reset")
        XCTAssertEqual(calls.first?.params["seq"]?.intValue, 5)
        XCTAssertEqual(try log.events().map(\.seq), [5, 6])
        let seq = await MainActor.run { session.lastSeq }
        XCTAssertEqual(seq, 6)
        await session.stop()
    }

    func testReplayedReroutedMessageKeepsSnapshotLaneAndTimestamp() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let oldAgent = sampleAgent(
            id: "agent_old",
            botID: "bot_1",
            threadID: "thread_old",
            title: "Old lane"
        )
        let newAgent = sampleAgent(
            id: "agent_new",
            botID: "bot_1",
            threadID: "thread_new",
            title: "New lane"
        )
        let snapshotTime = "2026-12-20T09:00:00+00:00"
        let message = sampleMessage(
            id: "msg_rerouted",
            threadID: "thread_new",
            agentID: "agent_new",
            text: "rerouted",
            createdAt: snapshotTime
        )
        let connection = FakeConnection(handler: snapshotHandler(
            bots: [bot],
            agents: [oldAgent, newAgent],
            messages: [message]
        ))
        let fixedNow = Date(timeIntervalSince1970: 1_800_000_000)
        let session = await MainActor.run {
            Session(connection: connection, eventLog: log, clock: { fixedNow })
        }
        try await session.start()
        await connection.emitEvent(
            seq: 1,
            kind: "message.created",
            data: [
                "message_id": .string("msg_rerouted"),
                "thread_id": .string("thread_old"),
                "turn_id": .string("turn_1"),
                "agent_id": .string("agent_old"),
                "role": .string("user"),
                "parts": .array([.object(["type": .string("text"), "text": .string("rerouted")])]),
            ]
        )
        await connection.emitEvent(
            seq: 2,
            kind: "route.corrected",
            data: [
                "message_id": .string("msg_rerouted"),
                "job_id": .string("job_1"),
                "agent_id": .string("agent_new"),
            ]
        )
        let replayed = await waitUntil { session.lastSeq == 2 }
        XCTAssertTrue(replayed)
        let oldLane = await MainActor.run { session.messages(forThread: "thread_old") }
        let newLane = await MainActor.run { session.messages(forThread: "thread_new") }
        XCTAssertTrue(oldLane.isEmpty, "replayed creation must not duplicate in the old lane")
        XCTAssertEqual(newLane.map(\.id), ["msg_rerouted"])
        XCTAssertEqual(newLane.first?.agent_id, "agent_new")
        XCTAssertEqual(newLane.first?.created_at, snapshotTime)
        let stored = try log.messages().filter { $0.id == "msg_rerouted" }
        XCTAssertEqual(stored.count, 1)
        XCTAssertEqual(stored.first?.thread_id, "thread_new")
        XCTAssertEqual(stored.first?.agent_id, "agent_new")
        XCTAssertEqual(stored.first?.created_at, snapshotTime)
        await session.stop()
    }

    func testReplayedMessageEventKeepsSnapshotTimestamp() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let snapshotTime = "2026-12-20T09:00:00+00:00"
        let message = sampleMessage(id: "msg_known", text: "snapshot", createdAt: snapshotTime)
        let connection = FakeConnection(handler: snapshotHandler(
            bots: [bot],
            agents: [agent],
            messages: [message]
        ))
        let fixedNow = Date(timeIntervalSince1970: 1_800_000_000)
        let session = await MainActor.run {
            Session(connection: connection, eventLog: log, clock: { fixedNow })
        }
        try await session.start()
        await connection.emitEvent(
            seq: 1,
            kind: "message.created",
            data: [
                "message_id": .string("msg_known"),
                "thread_id": .string("thread_1"),
                "turn_id": .string("turn_1"),
                "agent_id": .string("agent_1"),
                "role": .string("user"),
                "parts": .array([.object(["type": .string("text"), "text": .string("replayed")])]),
            ]
        )
        let updated = await waitUntil { session.lastSeq == 1 }
        XCTAssertTrue(updated)
        let messages = await MainActor.run { session.messages(forBot: "bot_1") }
        XCTAssertEqual(messages.first?.created_at, snapshotTime)
        XCTAssertEqual(try log.messages().first?.created_at, snapshotTime)
        await session.stop()
    }

    func testLiveMessageStampsStrictlyIncreaseWithFixedClock() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let connection = FakeConnection(handler: snapshotHandler(bots: [bot], agents: [agent]))
        let fixedNow = Date(timeIntervalSince1970: 1_800_000_000.123456)
        let session = await MainActor.run {
            Session(connection: connection, eventLog: log, clock: { fixedNow })
        }
        try await session.start()
        for (seq, id) in [(1, "msg_live_1"), (2, "msg_live_2")] {
            await connection.emitEvent(
                seq: seq,
                kind: "message.created",
                data: [
                    "message_id": .string(id),
                    "thread_id": .string("thread_1"),
                    "turn_id": .string("turn_1"),
                    "agent_id": .string("agent_1"),
                    "role": .string("assistant"),
                    "parts": .array([.object(["type": .string("text"), "text": .string(id)])]),
                ]
            )
        }
        let updated = await waitUntil { session.lastSeq == 2 }
        XCTAssertTrue(updated)
        let messages = await MainActor.run { session.messages(forBot: "bot_1") }
        XCTAssertEqual(messages.map(\.id), ["msg_live_1", "msg_live_2"])
        let first = try XCTUnwrap(messages.first { $0.id == "msg_live_1" })
        let second = try XCTUnwrap(messages.first { $0.id == "msg_live_2" })
        XCTAssertLessThan(first.created_at, second.created_at)
        await session.stop()
    }

    func testLastSeqAdvancesOnlyAfterTheEventIsVisible() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let newAgent = sampleAgent(
            id: "agent_new",
            botID: "bot_1",
            threadID: "thread_new",
            title: "New lane"
        )
        let base = snapshotHandler(bots: [sampleBot()], agents: [])
        let (gate, release) = AsyncStream.makeStream(of: Void.self)
        let connection = FakeConnection { method, params in
            if method == "agents.get" {
                // Hold the message's projection at the lookup of its unknown agent.
                for await _ in gate {}
                return encodedObject(newAgent)
            }
            return try await base(method, params)
        }
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        await connection.emitEvent(
            seq: 1,
            kind: "message.created",
            data: [
                "message_id": .string("msg_new"),
                "thread_id": .string("thread_new"),
                "turn_id": .string("turn_new"),
                "agent_id": .string("agent_new"),
                "role": .string("user"),
                "parts": .array([.object(["type": .string("text"), "text": .string("first")])]),
            ]
        )
        var lookedUp = false
        for _ in 0..<500 where !lookedUp {
            lookedUp = await connection.requests.contains { $0.method == "agents.get" }
            if !lookedUp { try await Task.sleep(for: .milliseconds(10)) }
        }
        XCTAssertTrue(lookedUp)
        let early = await MainActor.run { session.lastSeq }
        XCTAssertEqual(early, 0, "the cursor must not pass an event whose message is not visible yet")
        release.finish()
        let advanced = await waitUntil { session.lastSeq == 1 }
        XCTAssertTrue(advanced)
        let ids = await MainActor.run { session.messages(forBot: "bot_1").map(\.id) }
        XCTAssertEqual(ids, ["msg_new"])
        await session.stop()
    }

    func testReplayedSurfaceUpdateAlreadyInSnapshotIsNotDuplicated() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let state: [JSONObject] = [
            [
                "version": .string("v0.9"),
                "updateComponents": .object([
                    "surfaceId": .string("surface_1"),
                    "components": .array([]),
                ]),
            ],
        ]
        let raw = JSONValue.array(state.map { .object($0) }).canonicalString
        let message = MessageRecord(
            agent_id: "agent_1",
            author: "bot_1",
            created_at: "2026-12-23T00:00:02+00:00",
            id: "msg_surface",
            parts: [[
                "type": "ui_surface",
                "surface_id": "surface_1",
                "version": "2",
                "messages": raw,
            ]],
            role: "assistant",
            thread_id: "thread_1",
            turn_id: "turn_1"
        )
        let connection = FakeConnection()
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" { return encodedObject(BotsListResult(bots: [bot])) }
            if method == "agents.list" { return encodedObject(AgentsListResult(agents: [agent])) }
            if method == "messages.list" {
                return encodedObject(MessagesListResult(messages: [message], next_cursor: nil))
            }
            if method == "pending.list" { return encodedObject(PendingListResult(pending: [])) }
            if method == "sync.since" {
                let seq = params["seq"]?.intValue ?? -1
                if seq == 0 {
                    await connection.emitEvent(
                        seq: 1,
                        kind: "ui.surface",
                        data: [
                            "surface_id": .string("surface_1"),
                            "version": .int(2),
                            "messages": .array([.object([
                                "version": .string("v0.9"),
                                "updateComponents": .object([
                                    "surfaceId": .string("surface_1"),
                                    "components": .array([]),
                                ]),
                            ])]),
                        ]
                    )
                    try? await Task.sleep(nanoseconds: 30_000_000)
                    return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
                }
                return encodedObject(SyncSinceResult(host_seq: 1, more: false, next_seq: 1))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        }
        try await session.start()
        let updated = await waitUntil { session.lastSeq == 1 }
        XCTAssertTrue(updated)
        let surfaces = await MainActor.run { session.surfaces["surface_1"] }
        XCTAssertEqual(surfaces?.count, 1, "replayed version 2 must not append to snapshot version 2")
        XCTAssertEqual(try log.surfaces()["surface_1"]?.count, 1)
        await session.stop()
    }

    func testFailedRefreshDiscardsBufferedLiveEventAndRetriesFromBaseline() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        try log.saveBots([bot])
        try log.append(seq: 7, kind: "system.ping", data: ["seq": .int(7)])
        let base = snapshotHandler(bots: [bot], agents: [agent], hostSeq: 101)
        let liveGate = ResyncOnce()
        let failSync = ResyncOnce()
        let connection = FakeConnection(welcomeHostSeq: 101)
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        await connection.setHandler { method, params in
            if method == "bots.list" {
                if await liveGate.takeFirst() {
                    await connection.emitEvent(seq: 101, kind: "system.ping", data: ["seq": .int(101)])
                    try? await Task.sleep(nanoseconds: 20_000_000)
                }
                return encodedObject(BotsListResult(bots: [bot]))
            }
            if method == "sync.since" {
                let seq = params["seq"]?.intValue ?? -1
                XCTAssertEqual(seq, 7, "both failed and retried sync start at the baseline cursor")
                if await failSync.takeFirst() {
                    throw ProtocolRPCError(code: "unavailable", message: "try again")
                }
                for eventSeq in 8...100 {
                    await connection.emitEvent(
                        seq: eventSeq,
                        kind: "system.ping",
                        data: ["seq": .int(eventSeq)]
                    )
                }
                try? await Task.sleep(nanoseconds: 5_000_000)
                return encodedObject(SyncSinceResult(host_seq: 100, more: false, next_seq: 100))
            }
            return try await base(method, params)
        }
        do {
            try await session.start()
            XCTFail("expected sync failure")
        } catch {}
        XCTAssertEqual(try log.events().map(\.seq), [7], "failed refresh must not flush buffered 101")
        let seqAfterFailure = await MainActor.run { session.lastSeq }
        XCTAssertEqual(seqAfterFailure, 7)
        let firstSync = await connection.requests.filter { $0.method == "sync.since" }
        XCTAssertEqual(firstSync.map { $0.params["seq"]?.intValue }, [7])
        let failedStatus = await MainActor.run { session.status }
        XCTAssertEqual(failedStatus, .closed, "failed initial sync must reset the session for retry")

        try await session.start()
        let recovered = await waitUntil { session.lastSeq == 100 }
        XCTAssertTrue(recovered)
        XCTAssertEqual(try log.events().map(\.seq), [7] + Array(8...100))
        let syncRequests = await connection.requests.filter { $0.method == "sync.since" }
        XCTAssertEqual(syncRequests.map { $0.params["seq"]?.intValue }, [7, 7])
        await session.stop()
    }

    func testSnapshotReloadDropsRemovedSurfaces() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let bot = sampleBot()
        let agent = sampleAgent()
        let staleState: [JSONObject] = [["version": .string("v0.9")]]
        try log.upsertSurface(surfaceID: "surface_obsolete", state: staleState)
        let currentState: [JSONObject] = [
            [
                "version": .string("v0.9"),
                "updateComponents": .object([
                    "surfaceId": .string("surface_current"),
                    "components": .array([]),
                ]),
            ],
        ]
        let raw = JSONValue.array(currentState.map { .object($0) }).canonicalString
        let message = MessageRecord(
            agent_id: "agent_1",
            author: "bot_1",
            created_at: "2026-12-23T00:00:02+00:00",
            id: "msg_surface",
            parts: [[
                "type": "ui_surface",
                "surface_id": "surface_current",
                "version": "1",
                "messages": raw,
            ]],
            role: "assistant",
            thread_id: "thread_1",
            turn_id: "turn_1"
        )
        let connection = FakeConnection(handler: snapshotHandler(
            bots: [bot],
            agents: [agent],
            messages: [message]
        ))
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        try await session.start()
        let keys = await MainActor.run { Array(session.surfaces.keys) }
        XCTAssertEqual(keys, ["surface_current"])
        XCTAssertEqual(Set(try log.surfaces().keys), ["surface_current"])
        await session.stop()
    }

    func testFrameVectorsRoundTrip() throws {
        let url = TestPaths.fixture("contracts/vectors/frames.json")
        let data = try Data(contentsOf: url)
        let vectors = try JSONDecoder().decode(JSONObject.self, from: data)
        XCTAssertFalse(vectors.isEmpty)
        for key in vectors.keys.sorted() {
            let canonical = vectors[key]?.canonicalString ?? ""
            let frame = try FrameCodec.decode(canonical)
            let encoded = try FrameCodec.encode(frame)
            XCTAssertEqual(encoded, canonical, "frame vector \(key) must round-trip")
        }
    }

    func testConnectionConformance() async throws {
        let host = try await TestHost.start()
        defer { Task { await host.stop() } }
        let connection = WebSocketConnection(
            url: host.websocketURL,
            tokenProvider: { try TokenFile.read(home: host.home) }
        )
        try await ConnectionConformance.run(connection: connection)
        await host.stop()
    }

    func testLinkConnectionOwnsSignalingOnClose() async throws {
        let defaultSignal = RecordingSignalingConnection()
        let defaultLink = LinkConnection(signaling: defaultSignal)
        await defaultLink.close()
        XCTAssertEqual(
            defaultSignal.closeCount,
            0,
            "existing callers keep ownership of the signaling connection"
        )

        let directSignal = RecordingSignalingConnection()
        let direct = LinkConnection(signaling: directSignal, ownsSignaling: true)
        await direct.close()
        XCTAssertEqual(directSignal.closeCount, 1)

        let edgeSignal = RecordingSignalingConnection()
        let edge = LinkConnection(signaling: edgeSignal, ownsSignaling: true)
        await edge.close()
        XCTAssertEqual(edgeSignal.closeCount, 1)

        let primarySignal = RecordingSignalingConnection()
        let fallbackSignal = RecordingSignalingConnection()
        let primary = LinkConnection(signaling: primarySignal, ownsSignaling: true)
        let fallback = LinkConnection(signaling: fallbackSignal, ownsSignaling: true)
        let connection = FallbackConnection(primary: primary, fallback: fallback)
        await connection.close()
        XCTAssertEqual(primarySignal.closeCount, 1)
        XCTAssertEqual(fallbackSignal.closeCount, 1)
    }

#if os(macOS)
    private func fallbackProfile(_ host: TestHost) -> HostProfile {
        HostProfile(
            hostID: "fallback-\(UUID().uuidString)",
            name: "Fallback Test",
            url: host.websocketURL.absoluteString,
            tokenSource: .tokenHome(host.home.path),
            kind: .local
        )
    }

    private func waitForStatus(
        _ connection: any Connection,
        _ expected: ConnectionStatus,
        timeout: TimeInterval = 8
    ) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if await connection.status() == expected {
                return true
            }
            try? await Task.sleep(nanoseconds: 10_000_000)
        }
        return await connection.status() == expected
    }

    private func assertChatWorks(in session: Session) async throws {
        let bot = try await session.createBot(name: "Fallback chat")
        let sent = try await session.sendMessage(botID: bot.id, text: "hello over fallback")
        XCTAssertFalse(sent.job_id.isEmpty, "chat message must reach the host over the fallback")
        XCTAssertFalse(sent.agent_id.isEmpty)
        let connected = await waitUntil {
            session.status == .connected
        }
        XCTAssertTrue(connected, "app must stay connected after chat")
    }

    func testFallbackConnectionChatsWhenSevnLinkIsMissing() async throws {
        let host = try await TestHost.start(link: false)
        defer { Task { await host.stop() } }
        let connection = FallbackConnection(
            profile: fallbackProfile(host),
            linkHandshakeTimeout: .milliseconds(150),
            requestTimeout: .seconds(10)
        )
        defer { Task { await connection.close() } }
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let session = await MainActor.run {
            Session(connection: connection, eventLog: log)
        }
        try await session.start()
        let started = await MainActor.run { session.status }
        XCTAssertEqual(started, .connected)
        try await assertChatWorks(in: session)
        let connectionStatus = await connection.status()
        XCTAssertEqual(connectionStatus, .connected)
        await session.stop()
        await connection.close()
        await host.stop()
    }

    func testFallbackConnectionChatsWhenSevnLinkFailsToStart() async throws {
        let host = try await TestHost.start(link: false)
        defer { Task { await host.stop() } }
        let primary = FakeConnection()
        await primary.failNextConnect(ConnectionError.transport("sevn-link failed to start"))
        let fallback = WebSocketConnection(
            profile: fallbackProfile(host),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 20,
            requestTimeout: .seconds(10)
        )
        let connection = FallbackConnection(primary: primary, fallback: fallback)
        defer { Task { await connection.close() } }
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let session = await MainActor.run {
            Session(connection: connection, eventLog: log)
        }
        try await session.start()
        let connects = await primary.connectCount
        XCTAssertEqual(connects, 1)
        let fallbackStatus = await fallback.status()
        XCTAssertEqual(fallbackStatus, .connected)
        try await assertChatWorks(in: session)
        let connectionStatus = await connection.status()
        XCTAssertEqual(connectionStatus, .connected)
        await session.stop()
        await connection.close()
        await host.stop()
    }

    func testFallbackConnectionChatsAfterSevnLinkDrops() async throws {
        let host = try await TestHost.start(link: false)
        defer { Task { await host.stop() } }
        let primary = FakeConnection(handler: snapshotHandler())
        let fallback = WebSocketConnection(
            profile: fallbackProfile(host),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 20,
            requestTimeout: .seconds(10)
        )
        let connection = FallbackConnection(primary: primary, fallback: fallback)
        defer { Task { await connection.close() } }
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let session = await MainActor.run {
            Session(connection: connection, eventLog: log)
        }
        try await session.start()
        let started = await MainActor.run { session.status }
        XCTAssertEqual(started, .connected)
        await primary.emitStatus(.reconnecting)
        let primaryClosed = await waitForStatus(primary, .closed)
        XCTAssertTrue(primaryClosed, "link drop must switch away from the primary")
        let fallbackConnected = await waitForStatus(fallback, .connected)
        XCTAssertTrue(fallbackConnected, "fallback WebSocket must connect after the link drops")
        try await assertChatWorks(in: session)
        let fallbackStatus = await fallback.status()
        XCTAssertEqual(fallbackStatus, .connected)
        let connectionStatus = await connection.status()
        XCTAssertEqual(connectionStatus, .connected)
        await session.stop()
        await connection.close()
        await host.stop()
    }

    func testFallbackConnectionChatsDuringFallbackAndReturnsToLinkForVideo() async throws {
        let host = try await TestHost.start(link: false)
        defer { Task { await host.stop() } }
        let base = snapshotHandler()
        let primary = FakeConnection(handler: base)
        await primary.setHandler { method, params in
            if method == "screen.open" {
                return encodedObject(
                    ScreenOpenResult(
                        session_id: "scr_link",
                        signal: ScreenSignal(mode: .view, session_id: "scr_link", source: .host)
                    )
                )
            }
            if method == "screen.close" {
                return encodedObject(ScreenCloseResult(closed: true))
            }
            return try await base(method, params)
        }
        let fallback = WebSocketConnection(
            profile: fallbackProfile(host),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 20,
            requestTimeout: .seconds(10)
        )
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 60,
            retryMaxMillis: 120
        )
        defer { Task { await connection.close() } }
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let session = await MainActor.run {
            Session(connection: connection, eventLog: log)
        }
        try await session.start()
        let initialReason = await connection.liveVideoUnavailableReason()
        XCTAssertNil(initialReason, "live video is available on the link connection")
        // Keep the first retry failing so the fallback stays active long enough to
        // observe its reason and chat over it before the link succeeds.
        await primary.failNextConnect(ConnectionError.transport("link still down"))

        await primary.emitStatus(.reconnecting)
        let fallbackConnected = await waitForStatus(fallback, .connected)
        XCTAssertTrue(fallbackConnected, "chat fallback connects after the link drops")
        let fallbackReason = await connection.liveVideoUnavailableReason()
        let reason = try XCTUnwrap(fallbackReason)
        XCTAssertTrue(reason.lowercased().contains("video"), reason)
        XCTAssertTrue(reason.lowercased().contains("fallback"), reason)
        try await assertChatWorks(in: session)

        let restored = await waitUntilAsync {
            let count = await primary.connectCount
            let reason = await connection.liveVideoUnavailableReason()
            return count >= 3 && reason == nil
        }
        XCTAssertTrue(restored, "primary link returns after retries and clears the fallback")
        let primaryOperations = await primary.operations
        for (index, operation) in primaryOperations.enumerated() where operation.hasPrefix("connect:") {
            if index == 0 { continue }
            XCTAssertTrue(
                primaryOperations[index - 1].hasPrefix("setLastSeq:"),
                "primary connect must await setLastSeq first: \(primaryOperations)"
            )
        }
        let before = await primary.requests.count
        let opened = try await session.calls.screenOpen(
            botID: "bot_1",
            source: .host,
            mode: .view
        )
        XCTAssertEqual(opened.session_id, "scr_link", "video opens again over the restored link")
        let after = await primary.requests.count
        XCTAssertGreaterThan(after, before)
        let connected = await connection.status()
        XCTAssertEqual(connected, .connected)
        await session.stop()
        await connection.close()
        await host.stop()
    }

    func testFallbackConnectionCarriesSeqAndWaitsForStreamingAndRequests() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        await fallback.setHandler { method, _ in
            if method == "slow" {
                try await Task.sleep(nanoseconds: 500_000_000)
                return ["ok": .bool(true)]
            }
            return [:]
        }
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 150,
            retryMaxMillis: 300
        )
        defer { Task { await connection.close() } }
        let updates = await connection.updates()
        let collector = SequenceCollector()
        let pump = Task {
            for await update in updates {
                if case .frame(.evt(let event)) = update {
                    await collector.append(event.s)
                }
            }
        }
        try await connection.connect()
        await primary.emitEvent(seq: 5, kind: "bot.updated", data: ["bot_id": .string("bot_1")])
        let sawFive = await waitUntilAsync { await collector.seqs.contains(5) }
        XCTAssertTrue(sawFive)

        await primary.emitStatus(.reconnecting)
        let fallbackConnected = await waitForStatus(fallback, .connected)
        XCTAssertTrue(fallbackConnected)
        let firstFallbackOps = await fallback.operations
        XCTAssertEqual(
            Array(firstFallbackOps.suffix(2)),
            ["setLastSeq:5", "connect:5"],
            "fallback must await setLastSeq before connecting: \(firstFallbackOps)"
        )
        await fallback.emitEvent(seq: 7, kind: "bot.updated", data: ["bot_id": .string("bot_1")])
        let sawSeven = await waitUntilAsync { await collector.seqs.contains(7) }
        XCTAssertTrue(sawSeven)

        // A streaming reply holds the link in fallback even after primary reconnects.
        await fallback.emitTick(
            kind: "turn.delta",
            data: ["agent_id": .string("agent_1"), "text": .string("partial")]
        )
        let primaryReconnected = await waitUntilAsync { await primary.connectCount >= 2 }
        XCTAssertTrue(primaryReconnected)
        try await Task.sleep(nanoseconds: 100_000_000)
        let waitingOnStream = await connection.liveVideoUnavailableReason()
        XCTAssertNotNil(waitingOnStream, "must not switch while a reply is streaming")
        await fallback.emitTick(
            kind: "turn.finished",
            data: ["agent_id": .string("agent_1")]
        )
        let promotedAfterStream = await waitUntilAsync {
            await connection.liveVideoUnavailableReason() == nil
        }
        XCTAssertTrue(promotedAfterStream)
        let primarySeqAfterPromotion = await primary.lastSeqValue
        XCTAssertEqual(primarySeqAfterPromotion, 7, "promotion carries the latest seq")
        let primaryOps = await primary.operations
        XCTAssertTrue(
            primaryOps.contains("setLastSeq:7"),
            "promotion updates the primary cursor: \(primaryOps)"
        )

        // A second drop waits for an in-flight request to finish before returning.
        await primary.emitStatus(.reconnecting)
        let fallbackReconnected = await waitForStatus(fallback, .connected)
        XCTAssertTrue(fallbackReconnected)
        let slow = Task { try await connection.request(method: "slow", params: [:]) }
        let primaryReconnectedAgain = await waitUntilAsync { await primary.connectCount >= 3 }
        XCTAssertTrue(primaryReconnectedAgain)
        try await Task.sleep(nanoseconds: 100_000_000)
        let waitingOnRequest = await connection.liveVideoUnavailableReason()
        XCTAssertNotNil(waitingOnRequest, "must not switch while a request is in flight")
        let slowResult = try await slow.value
        XCTAssertEqual(slowResult["ok"]?.boolValue, true)
        let promotedAfterRequest = await waitUntilAsync {
            await connection.liveVideoUnavailableReason() == nil
        }
        XCTAssertTrue(promotedAfterRequest)
        let fallbackOps = await fallback.operations
        for (index, operation) in fallbackOps.enumerated() where operation.hasPrefix("connect:") {
            XCTAssertTrue(
                index > 0 && fallbackOps[index - 1].hasPrefix("setLastSeq:"),
                "fallback connect must await setLastSeq first: \(fallbackOps)"
            )
        }
        await primary.emitEvent(seq: 9, kind: "bot.updated", data: ["bot_id": .string("bot_1")])
        let sawNine = await waitUntilAsync { await collector.seqs.contains(9) }
        XCTAssertTrue(sawNine)
        let seqs = await collector.seqs
        XCTAssertEqual(seqs, [5, 7, 9], "events are neither lost nor repeated across switches")
        pump.cancel()
    }
    func testFallbackConnectionDeliversSharedStandbyAndQueuedFallbackEventOnce() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 30,
            retryMaxMillis: 60,
            standbyEventLimit: 8
        )
        defer { Task { await connection.close() } }
        let updates = await connection.updates()
        let collector = SequenceCollector()
        let pump = Task {
            for await update in updates {
                if case .frame(.evt(let event)) = update {
                    await collector.append(event.s)
                }
            }
        }
        try await connection.connect()
        await primary.emitEvent(seq: 5, kind: "bot.updated", data: ["bot_id": .string("bot_1")])
        let sawFive = await waitUntilAsync { await collector.seqs.contains(5) }
        XCTAssertTrue(sawFive)

        await primary.emitStatus(.reconnecting)
        let fallbackConnected = await waitForStatus(fallback, .connected)
        XCTAssertTrue(fallbackConnected)
        await fallback.emitTick(
            kind: "turn.delta",
            data: ["agent_id": .string("agent_1"), "text": .string("holding")]
        )
        let primaryStandby = await waitUntilAsync { await primary.connectCount >= 2 }
        XCTAssertTrue(primaryStandby)
        try await Task.sleep(nanoseconds: 30_000_000)

        // The primary delivers event 7 while on standby, and the fallback has the
        // same event queued but not yet handled when the switch happens.
        await primary.emitEvent(seq: 7, kind: "bot.updated", data: ["bot_id": .string("bot_1")])
        await fallback.setHoldingEvents(true)
        await fallback.emitEvent(seq: 7, kind: "bot.updated", data: ["bot_id": .string("bot_1")])
        try await Task.sleep(nanoseconds: 30_000_000)
        await fallback.emitTick(
            kind: "turn.finished",
            data: ["agent_id": .string("agent_1")]
        )
        let promoted = await waitUntilAsync {
            let reason = await connection.liveVideoUnavailableReason()
            if reason != nil { return false }
            let seqs = await collector.seqs
            return seqs.contains(7)
        }
        XCTAssertTrue(promoted)
        await fallback.releaseHeldEvents()
        try await Task.sleep(nanoseconds: 40_000_000)
        let firstSeqs = await collector.seqs
        XCTAssertEqual(firstSeqs, [5, 7], "the shared event must be received exactly once")

        // If the fallback already delivered event 9 before promotion, the standby
        // copy must not repeat it.
        await fallback.setHoldingEvents(false)
        await primary.emitStatus(.reconnecting)
        let fallbackAgain = await waitForStatus(fallback, .connected)
        XCTAssertTrue(fallbackAgain)
        await fallback.emitTick(
            kind: "turn.delta",
            data: ["agent_id": .string("agent_1"), "text": .string("holding")]
        )
        let primaryStandbyAgain = await waitUntilAsync { await primary.connectCount >= 3 }
        XCTAssertTrue(primaryStandbyAgain)
        try await Task.sleep(nanoseconds: 30_000_000)
        await primary.emitEvent(seq: 9, kind: "bot.updated", data: ["bot_id": .string("bot_1")])
        await fallback.emitEvent(seq: 9, kind: "bot.updated", data: ["bot_id": .string("bot_1")])
        let sawNine = await waitUntilAsync { await collector.seqs.contains(9) }
        XCTAssertTrue(sawNine)
        await fallback.emitTick(
            kind: "turn.finished",
            data: ["agent_id": .string("agent_1")]
        )
        let promotedAgain = await waitUntilAsync {
            await connection.liveVideoUnavailableReason() == nil
        }
        XCTAssertTrue(promotedAgain)
        try await Task.sleep(nanoseconds: 40_000_000)
        let finalSeqs = await collector.seqs
        XCTAssertEqual(finalSeqs, [5, 7, 9], "events must not repeat across the switch")
        pump.cancel()
    }

    func testFallbackConnectionAbandonsStandbyAttemptWhenEventsOverflow() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 20,
            retryMaxMillis: 40,
            standbyEventLimit: 2
        )
        defer { Task { await connection.close() } }
        let updates = await connection.updates()
        let collector = SequenceCollector()
        let pump = Task {
            for await update in updates {
                switch update {
                case .frame(.evt(let event)):
                    await collector.append(event.s)
                case .frame(.tick(let tick)):
                    await collector.appendTick(tick.k)
                default:
                    break
                }
            }
        }
        try await connection.connect()
        await primary.emitEvent(seq: 1, kind: "bot.updated", data: ["bot_id": .string("bot_1")])
        let sawOne = await waitUntilAsync { await collector.seqs.contains(1) }
        XCTAssertTrue(sawOne)

        await primary.blockConnect()
        await primary.emitStatus(.reconnecting)
        let fallbackConnected = await waitForStatus(fallback, .connected)
        XCTAssertTrue(fallbackConnected)
        await fallback.emitTick(
            kind: "turn.delta",
            data: ["agent_id": .string("agent_1"), "text": .string("holding")]
        )
        // Wait for the fallback pump to observe the holding tick before the primary
        // retry can promote; otherwise the test races promotion and does not test overflow.
        let holdingObserved = await waitUntilAsync {
            await collector.ticks.contains("turn.delta")
        }
        XCTAssertTrue(holdingObserved, "the fallback must process the holding tick")
        await primary.releaseConnect()
        let primaryStandby = await waitUntilAsync { await primary.connectCount >= 2 }
        XCTAssertTrue(primaryStandby)
        try await Task.sleep(nanoseconds: 30_000_000)
        for seq in 2...4 {
            await primary.emitEvent(
                seq: seq,
                kind: "bot.updated",
                data: ["bot_id": .string("bot_1")]
            )
        }
        let retried = await waitUntilAsync { await primary.connectCount >= 3 }
        XCTAssertTrue(retried, "overflow must abandon the standby attempt and retry")
        let heldSeqs = await collector.seqs
        XCTAssertEqual(heldSeqs, [1], "abandoned standby events must not be emitted")
        await fallback.emitTick(
            kind: "turn.finished",
            data: ["agent_id": .string("agent_1")]
        )
        let promoted = await waitUntilAsync {
            await connection.liveVideoUnavailableReason() == nil
        }
        XCTAssertTrue(promoted)
        pump.cancel()
    }

    func testFallbackConnectionReturnsToLinkAfterFallbackDropsDuringAReply() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 50,
            retryMaxMillis: 100
        )
        defer { Task { await connection.close() } }
        try await connection.connect()
        await primary.blockConnect()
        await primary.emitStatus(.reconnecting)
        let fellBack = await waitForStatus(fallback, .connected)
        XCTAssertTrue(fellBack)
        let connected = await waitForStatus(connection, .connected)
        XCTAssertTrue(connected)
        await fallback.emitTick(
            kind: "turn.delta",
            data: ["agent_id": .string("agent_1"), "text": .string("partial")]
        )
        await primary.releaseConnect()
        let retried = await waitUntilAsync { await primary.connectCount >= 2 }
        XCTAssertTrue(retried)
        try await Task.sleep(nanoseconds: 100_000_000)
        let waiting = await connection.liveVideoUnavailableReason()
        XCTAssertNotNil(waiting, "must not switch while a reply is streaming")
        // The dropped connection never says that the reply ended.
        await fallback.emitStatus(.reconnecting)
        let promoted = await waitUntilAsync {
            await connection.liveVideoUnavailableReason() == nil
        }
        XCTAssertTrue(promoted, "a reply lost with the fallback must not block the link")
        let status = await connection.status()
        XCTAssertEqual(status, .connected)
    }

    func testPromotedLinkDoesNotRepeatTextTheFallbackAlreadyDelivered() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 50,
            retryMaxMillis: 50
        )
        defer { Task { await connection.close() } }
        let updates = await connection.updates()
        let collector = SequenceCollector()
        let pump = Task {
            for await update in updates {
                if case .frame(.tick(let tick)) = update, let mark = tick.d["mark"]?.intValue {
                    await collector.append(mark)
                } else if case .frame(.evt(let event)) = update {
                    await collector.append(-event.s)
                }
            }
        }
        defer { pump.cancel() }
        func delta(_ mark: Int) -> JSONObject {
            ["agent_id": .string("agent_1"), "text": .string("text"), "mark": .int(mark)]
        }
        let agent: JSONObject = ["agent_id": .string("agent_1")]
        try await connection.connect()
        await primary.blockConnect()
        await primary.emitStatus(.reconnecting)
        let fellBack = await waitForStatus(fallback, .connected)
        XCTAssertTrue(fellBack)
        await fallback.emitTick(kind: "turn.delta", data: delta(1))
        await fallback.emitEvent(seq: 9, kind: "turn.finished", data: agent)
        let delivered = await waitUntilAsync { await collector.seqs == [1, -9] }
        XCTAssertTrue(delivered)
        await primary.releaseConnect()
        let promoted = await waitUntilAsync {
            let connects = await primary.connectCount
            let reason = await connection.liveVideoUnavailableReason()
            return connects >= 2 && reason == nil
        }
        XCTAssertTrue(promoted)
        // The link lags: its copy of the finished reply arrives only now.
        await primary.emitTick(kind: "turn.delta", data: delta(2))
        await primary.emitEvent(seq: 9, kind: "turn.finished", data: agent)
        await primary.emitTick(kind: "turn.delta", data: delta(3))
        let caughtUp = await waitUntilAsync { await collector.seqs.contains(3) }
        XCTAssertTrue(caughtUp, "text after the last delivered event is new")
        let marks = await collector.seqs
        XCTAssertEqual(marks, [1, -9, -9, 3], "the event log drops the repeated event itself")
    }

    func testPromotedLinkThatStartedUpToDateDeliversTextAtOnce() async throws {
        let primary = FakeConnection(welcomeHostSeq: 9)
        let fallback = FakeConnection()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 50,
            retryMaxMillis: 50
        )
        defer { Task { await connection.close() } }
        let updates = await connection.updates()
        let collector = SequenceCollector()
        let pump = Task {
            for await update in updates {
                if case .frame(.tick(let tick)) = update, let mark = tick.d["mark"]?.intValue {
                    await collector.append(mark)
                }
            }
        }
        defer { pump.cancel() }
        try await connection.connect()
        await connection.setLastSeq(9)
        await primary.emitStatus(.reconnecting)
        let promoted = await waitUntilAsync {
            let connects = await primary.connectCount
            let reason = await connection.liveVideoUnavailableReason()
            return connects >= 2 && reason == nil
        }
        XCTAssertTrue(promoted)
        await primary.emitTick(
            kind: "turn.delta",
            data: ["agent_id": .string("agent_1"), "text": .string("text"), "mark": .int(1)]
        )
        let delivered = await waitUntilAsync { await collector.seqs == [1] }
        XCTAssertTrue(delivered)
    }

    func testSessionSyncsWhenTheLinkRecoversAfterAFailedStart() async throws {
        let primary = FakeConnection(handler: snapshotHandler())
        await primary.failNextConnect(ConnectionError.transport("link down"))
        let fallback = FakeConnection()
        await fallback.failNextConnect(ConnectionError.transport("socket down"))
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 100,
            retryMaxMillis: 100
        )
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        do {
            try await session.start()
            XCTFail("start must fail while both connections are down")
        } catch {
            XCTAssertEqual(error as? ConnectionError, .transport("socket down"))
        }
        let synced = await waitUntilAsync {
            await primary.requests.contains { $0.method == "sync.since" }
        }
        XCTAssertTrue(synced, "the first welcome after a failed start must load the state")
        let status = await MainActor.run { session.status }
        XCTAssertEqual(status, .connected)
        await session.stop()
    }

    func testLateFallbackFailureDoesNotUndoTheRecoveredLink() async throws {
        let primary = FakeConnection(handler: snapshotHandler())
        await primary.failNextConnect(ConnectionError.transport("link down"))
        let fallback = FakeConnection()
        await fallback.failNextConnect(ConnectionError.transport("socket down"))
        await fallback.blockConnect()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 50,
            retryMaxMillis: 50
        )
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        let starting = Task { try await session.start() }
        let recovered = await waitForStatus(connection, .connected)
        XCTAssertTrue(recovered)
        await fallback.releaseConnect()
        try await starting.value
        try await Task.sleep(nanoseconds: 50_000_000)
        let status = await connection.status()
        XCTAssertEqual(status, .connected)
        let terminal = await connection.lastTerminalError()
        XCTAssertNil(terminal)
        let synced = await primary.requests.contains { $0.method == "sync.since" }
        XCTAssertTrue(synced)
        await session.stop()
    }

    func testFallbackConnectionReconnectsAfterClose() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 1_000,
            retryMaxMillis: 1_000
        )
        try await connection.connect()
        let firstConnected = await waitForStatus(connection, .connected)
        XCTAssertTrue(firstConnected)
        await connection.close()
        let closed = await connection.status()
        XCTAssertEqual(closed, .closed)
        try await connection.connect()
        let reconnected = await waitForStatus(connection, .connected)
        XCTAssertTrue(reconnected, "a closed fallback connection must reconnect")
        let primaryConnects = await primary.connectCount
        XCTAssertEqual(primaryConnects, 2)
        let fallbackConnects = await fallback.connectCount
        XCTAssertEqual(fallbackConnects, 0)
        await connection.close()
    }

    func testFallbackConnectionCloseDuringSuspendedInitialConnectSkipsConnect() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        await primary.blockUpdates()
        let connection = FallbackConnection(primary: primary, fallback: fallback)
        let task = Task { try await connection.connect() }
        let suspended = await waitUntilAsync { await primary.isWaitingForUpdates }
        XCTAssertTrue(suspended, "initial connect must be suspended in startPump")
        await connection.close()
        await primary.releaseUpdates()
        do {
            try await task.value
            XCTFail("connect must fail after close")
        } catch {
            XCTAssertEqual(error as? ConnectionError, .closed)
        }
        let primaryConnects = await primary.connectCount
        let fallbackConnects = await fallback.connectCount
        let status = await connection.status()
        XCTAssertEqual(primaryConnects, 0, "closed connection must not start the primary")
        XCTAssertEqual(fallbackConnects, 0, "closed connection must not start the fallback")
        XCTAssertEqual(status, .closed)
    }

    func testFallbackConnectionCloseDuringSuspendedSwitchSkipsFallbackConnect() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        await fallback.blockUpdates()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 1_000,
            retryMaxMillis: 1_000
        )
        defer { Task { await connection.close() } }
        try await connection.connect()
        let connected = await waitForStatus(connection, .connected)
        XCTAssertTrue(connected)
        await primary.emitStatus(.reconnecting)
        let suspended = await waitUntilAsync { await fallback.isWaitingForUpdates }
        XCTAssertTrue(suspended, "fallback switch must be suspended in startPump")
        await connection.close()
        await fallback.releaseUpdates()
        try await Task.sleep(nanoseconds: 100_000_000)
        let fallbackConnects = await fallback.connectCount
        let status = await connection.status()
        XCTAssertEqual(fallbackConnects, 0, "closed connection must not start the fallback")
        XCTAssertEqual(status, .closed)
    }
#endif
}

actor ResyncOnce {
    private var used = false

    func takeFirst() -> Bool {
        if used { return false }
        used = true
        return true
    }
}

actor CallCounter {
    private var value = 0

    func next() -> Int {
        value += 1
        return value
    }
}

actor SequenceCollector {
    private var values: [Int] = []
    private var tickKinds: [String] = []

    var seqs: [Int] { values }
    var ticks: [String] { tickKinds }

    func append(_ value: Int) {
        values.append(value)
    }

    func appendTick(_ kind: String) {
        tickKinds.append(kind)
    }
}

actor SyncSequence {
    private var seqs: [Int] = []
    private var calls = 0

    func handle(seq: Int) async throws -> JSONObject {
        seqs.append(seq)
        calls += 1
        if calls == 1 {
            throw ProtocolRPCError(
                code: "resync_required",
                message: "cursor pruned",
                data: ["min_seq": .int(5)]
            )
        }
        return encodedObject(SyncSinceResult(host_seq: 4, more: false, next_seq: 4))
    }

    func values() -> [Int] { seqs }
}
