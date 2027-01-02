import Foundation
import Security
import SevnContracts
import SevnKit

struct RecordedRequest: Equatable, Sendable {
    let method: String
    let params: JSONObject
    let opId: String?
}

/// In-memory `Connection` for unit and view tests.
actor FakeConnection: Connection {
    typealias Handler = @Sendable (String, JSONObject) async throws -> JSONObject

    private var handler: Handler
    private var recorded: [RecordedRequest] = []
    private var continuations: [UUID: AsyncStream<ConnectionUpdate>.Continuation] = [:]
    private var currentStatus: ConnectionStatus = .idle
    private var seq: Int = 0
    private var connects = 0
    private var connectErrors: [Error] = []
    private var terminalErrorValue: ConnectionError?
    private var liveVideoReason: String?
    private var operationLog: [String] = []
    private var holdingEvents = false
    private var heldEvents: [(seq: Int, kind: String, data: JSONObject)] = []
    private var updatesBlocked = false
    private var updatesWaiters: [CheckedContinuation<Void, Never>] = []
    private var updatesWaiting = false
    private var connectBlocked = false
    private var connectWaiters: [CheckedContinuation<Void, Never>] = []
    private var deferNextConnectStatus = false
    private var heldConnectStatus = false
    private var deferredWelcome: Welcome?
    private var connectCompletedCount = 0
    private var closeBlocked = false
    private var closeWaiters: [CheckedContinuation<Void, Never>] = []
    private var closeWaitingFlag = false
    private let welcomeHostSeq: Int
    private let welcomeOnConnect: Bool

    init(
        welcomeHostSeq: Int = 0,
        welcomeOnConnect: Bool = true,
        liveVideoUnavailableReason: String? = nil,
        handler: @escaping Handler = { method, _ in
            throw ProtocolRPCError(code: "method_not_found", message: "method not found: \(method)")
        }
    ) {
        self.welcomeHostSeq = welcomeHostSeq
        self.welcomeOnConnect = welcomeOnConnect
        self.liveVideoReason = liveVideoUnavailableReason
        self.handler = handler
    }

    func setHandler(_ handler: @escaping Handler) {
        self.handler = handler
    }

    var requests: [RecordedRequest] { recorded }
    var lastSeqValue: Int { seq }
    var connectCount: Int { connects }
    var connectCompleted: Int { connectCompletedCount }
    var operations: [String] { operationLog }

    /// Make the next successful `connect()` return before emitting `.connected`/welcome.
    func delayNextConnectStatus() {
        deferNextConnectStatus = true
    }

    /// Emit the status/welcome updates held by `delayNextConnectStatus()`.
    func releaseConnectStatus() {
        guard heldConnectStatus else { return }
        heldConnectStatus = false
        emit(.status(.connected))
        if let welcome = deferredWelcome {
            deferredWelcome = nil
            emit(.frame(.welcome(welcome)))
        }
    }

    func failNextConnect(_ error: Error) {
        connectErrors.append(error)
    }

    func setTerminalError(_ error: ConnectionError?) {
        terminalErrorValue = error
    }

    func setLiveVideoUnavailableReason(_ reason: String?) {
        liveVideoReason = reason
    }

    func connect() async throws {
        connects += 1
        operationLog.append("connect:\(seq)")
        if connectBlocked {
            await withCheckedContinuation { connectWaiters.append($0) }
        }
        if !connectErrors.isEmpty {
            throw connectErrors.removeFirst()
        }
        currentStatus = .connected
        if deferNextConnectStatus {
            deferNextConnectStatus = false
            heldConnectStatus = true
            if welcomeOnConnect {
                deferredWelcome = Welcome(caps: [], host_seq: welcomeHostSeq, proto: 1)
            }
        } else {
            emit(.status(.connected))
            if welcomeOnConnect {
                let welcome = Welcome(caps: [], host_seq: welcomeHostSeq, proto: 1)
                emit(.frame(.welcome(welcome)))
            }
        }
        connectCompletedCount += 1
    }

    func close() async {
        heldConnectStatus = false
        deferredWelcome = nil
        if closeBlocked {
            closeWaitingFlag = true
            await withCheckedContinuation { closeWaiters.append($0) }
            closeWaitingFlag = false
        }
        currentStatus = .closed
        emit(.status(.closed))
        for continuation in continuations.values {
            continuation.finish()
        }
        continuations = [:]
    }

    func request(method: String, params: JSONObject, opId: String?) async throws -> JSONObject {
        recorded.append(RecordedRequest(method: method, params: params, opId: opId))
        return try await handler(method, params)
    }

    func send(_ frame: ProtocolFrame) async throws {
        if case .req(let req) = frame {
            recorded.append(RecordedRequest(method: req.m, params: req.p, opId: req.p["op_id"]?.stringValue))
        }
    }

    func status() async -> ConnectionStatus {
        currentStatus
    }

    func lastTerminalError() async -> ConnectionError? {
        terminalErrorValue
    }

    func updates() async -> AsyncStream<ConnectionUpdate> {
        if updatesBlocked {
            updatesWaiting = true
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                if updatesBlocked {
                    updatesWaiters.append(continuation)
                } else {
                    continuation.resume()
                }
            }
            updatesWaiting = false
        }
        let id = UUID()
        return AsyncStream { continuation in
            continuations[id] = continuation
            continuation.yield(.status(currentStatus))
            continuation.onTermination = { [weak self] _ in
                Task { await self?.removeContinuation(id) }
            }
        }
    }

    private func removeContinuation(_ id: UUID) {
        continuations.removeValue(forKey: id)
    }

    func emit(_ frame: ProtocolFrame) {
        emit(.frame(frame))
    }

    func emitStatus(_ status: ConnectionStatus) {
        emit(.status(status))
    }

    var isWaitingForUpdates: Bool { updatesWaiting }

    func blockUpdates() {
        updatesBlocked = true
    }

    func releaseUpdates() {
        updatesBlocked = false
        let waiters = updatesWaiters
        updatesWaiters = []
        for waiter in waiters {
            waiter.resume()
        }
    }

    func blockConnect() {
        connectBlocked = true
    }

    var isWaitingForClose: Bool { closeWaitingFlag }

    func blockClose() {
        closeBlocked = true
    }

    func releaseClose() {
        closeBlocked = false
        let waiters = closeWaiters
        closeWaiters = []
        for waiter in waiters {
            waiter.resume()
        }
    }

    func releaseConnect() {
        connectBlocked = false
        let waiters = connectWaiters
        connectWaiters = []
        for waiter in waiters {
            waiter.resume()
        }
    }

    func setHoldingEvents(_ hold: Bool) {
        holdingEvents = hold
    }

    func releaseHeldEvents() {
        holdingEvents = false
        let queued = heldEvents
        heldEvents.removeAll()
        for event in queued {
            emit(.frame(.evt(Evt(d: event.data, k: event.kind, s: event.seq))))
        }
    }

    func emitEvent(seq: Int, kind: String, data: JSONObject) {
        if holdingEvents {
            heldEvents.append((seq, kind, data))
            return
        }
        emit(.frame(.evt(Evt(d: data, k: kind, s: seq))))
    }

    func emitTick(kind: String, data: JSONObject) {
        emit(.frame(.tick(Tick(d: data, k: kind))))
    }

    private func emit(_ update: ConnectionUpdate) {
        for continuation in continuations.values {
            continuation.yield(update)
        }
    }

    func setLastSeq(_ seq: Int) async {
        operationLog.append("setLastSeq:\(seq)")
        self.seq = seq
    }

    func resetLastSeq(to seq: Int) async {
        operationLog.append("resetLastSeq:\(seq)")
        self.seq = seq
    }

    func liveVideoUnavailableReason() async -> String? {
        liveVideoReason
    }
}

/// Handler helper: answers the snapshot calls Session makes during start.
@Sendable
func snapshotHandler(
    bots: [BotRecord] = [],
    agents: [AgentRecord] = [],
    messages: [MessageRecord] = [],
    pending: [PendingRecord] = [],
    hostSeq: Int = 0
) -> FakeConnection.Handler {
    { method, params in
        switch method {
        case "bots.list":
            return encodedObject(BotsListResult(bots: bots))
        case "agents.list":
            let botID = params["bot_id"]?.stringValue ?? ""
            return encodedObject(AgentsListResult(agents: agents.filter { $0.bot_id == botID }))
        case "messages.list":
            return encodedObject(MessagesListResult(messages: messages, next_cursor: nil))
        case "pending.list":
            return encodedObject(PendingListResult(pending: pending))
        case "sync.since":
            return encodedObject(
                SyncSinceResult(host_seq: hostSeq, more: false, next_seq: hostSeq)
            )
        case "system.info":
            throw ProtocolRPCError(code: "forbidden", message: "skipped in unit test")
        default:
            throw ProtocolRPCError(code: "method_not_found", message: "unexpected method \(method)")
        }
    }
}

@MainActor
func makeTestSession(
    log: EventLog,
    handler: @escaping FakeConnection.Handler
) -> (Session, FakeConnection) {
    let connection = FakeConnection(handler: handler)
    let session = Session(connection: connection, eventLog: log)
    return (session, connection)
}

func temporaryEventLog() throws -> (EventLog, URL) {
    let directory = FileManager.default.temporaryDirectory
        .appendingPathComponent("sevn-log-\(UUID().uuidString)", isDirectory: true)
    let log = try EventLog(directory: directory, hostID: "test")
    return (log, directory)
}

/// In-memory keychain used by logic tests so they do not depend on a login keychain.
final class MemoryKeychain: KeychainClient, @unchecked Sendable {
    private let lock = NSLock()
    private var items: [String: Data] = [:]
    private(set) var deletedAccounts: [String] = []
    private(set) var updatedAccounts: [String] = []
    var failureStatus: OSStatus?

    private func key(_ service: String, _ account: String, _ group: String?) -> String {
        "\(service)\u{0}\(account)\u{0}\(group ?? "")"
    }

    func read(service: String, account: String, accessGroup: String?) throws -> Data? {
        try lock.withLock {
            if let failureStatus { throw DeviceIdentityError.keychain(failureStatus) }
            return items[key(service, account, accessGroup)]
        }
    }

    func save(_ data: Data, service: String, account: String, accessGroup: String?) throws {
        try lock.withLock {
            if let failureStatus { throw DeviceIdentityError.keychain(failureStatus) }
            let itemKey = key(service, account, accessGroup)
            if items[itemKey] != nil {
                updatedAccounts.append(account)
            }
            items[itemKey] = data
        }
    }

    func delete(service: String, account: String, accessGroup: String?) throws {
        try lock.withLock {
            if let failureStatus { throw DeviceIdentityError.keychain(failureStatus) }
            deletedAccounts.append(account)
            items.removeValue(forKey: key(service, account, accessGroup))
        }
    }

    func accounts(service: String, accessGroup: String?) throws -> [String] {
        try lock.withLock {
            if let failureStatus { throw DeviceIdentityError.keychain(failureStatus) }
            let prefix = "\(service)\u{0}"
            let groupSuffix = "\u{0}\(accessGroup ?? "")"
            return items.keys.compactMap { itemKey in
                guard itemKey.hasPrefix(prefix), itemKey.hasSuffix(groupSuffix) else { return nil }
                let rest = itemKey.dropFirst(prefix.count)
                return String(rest.dropLast(groupSuffix.count))
            }.sorted()
        }
    }

    func resetActivity() {
        lock.withLock {
            deletedAccounts.removeAll()
            updatedAccounts.removeAll()
        }
    }

    func hasItem(service: String, account: String, accessGroup: String? = nil) -> Bool {
        lock.withLock { items[key(service, account, accessGroup)] != nil }
    }
}


/// Minimal signaling transport double: records connect/close/requests and can deliver
/// host ICE candidates through `HostCandidateDelivering`.
class RecordingSignalingConnection: Connection, HostCandidateDelivering, @unchecked Sendable {
    private let lock = NSLock()
    private var statusValue: ConnectionStatus = .idle
    private var closeCountValue = 0
    private var connectCountValue = 0
    private var recorded: [RecordedRequest] = []
    private var handler: (@Sendable (String, JSONObject) async throws -> JSONObject)?
    private var observers: [UUID: @Sendable (String) -> Void] = [:]
    private var continuations: [UUID: AsyncStream<ConnectionUpdate>.Continuation] = [:]

    var status: ConnectionStatus { lock.withLock { statusValue } }
    var closeCount: Int { lock.withLock { closeCountValue } }
    var connectCount: Int { lock.withLock { connectCountValue } }
    var requests: [RecordedRequest] { lock.withLock { recorded } }
    var observerCount: Int { lock.withLock { observers.count } }

    func setHandler(_ handler: @escaping @Sendable (String, JSONObject) async throws -> JSONObject) {
        lock.withLock { self.handler = handler }
    }

    func connect() async throws {
        lock.withLock {
            connectCountValue += 1
            statusValue = .connected
        }
        emit(.status(.connected))
    }

    func close() async {
        lock.withLock {
            closeCountValue += 1
            statusValue = .closed
        }
        emit(.status(.closed))
    }

    func request(method: String, params: JSONObject, opId: String?) async throws -> JSONObject {
        lock.withLock { recorded.append(RecordedRequest(method: method, params: params, opId: opId)) }
        let current = lock.withLock { handler }
        guard let current else { return [:] }
        return try await current(method, params)
    }

    func send(_ frame: ProtocolFrame) async throws {}

    func status() async -> ConnectionStatus { status }

    func lastTerminalError() async -> ConnectionError? { nil }

    func updates() async -> AsyncStream<ConnectionUpdate> {
        let id = UUID()
        return AsyncStream { continuation in
            lock.withLock {
                continuations[id] = continuation
                continuation.yield(.status(statusValue))
            }
            continuation.onTermination = { [weak self] _ in
                self?.lock.withLock { self?.continuations.removeValue(forKey: id) }
            }
        }
    }

    func setLastSeq(_ seq: Int) async {}
    func resetLastSeq(to seq: Int) async {}
    func liveVideoUnavailableReason() async -> String? { nil }

    private func emit(_ update: ConnectionUpdate) {
        let targets = lock.withLock { Array(continuations.values) }
        for continuation in targets {
            continuation.yield(update)
        }
    }

    func addHostCandidateObserver(
        _ handler: @escaping @Sendable (String) -> Void
    ) async -> UUID {
        let id = UUID()
        lock.withLock { observers[id] = handler }
        return id
    }

    func removeHostCandidateObserver(_ id: UUID) async {
        lock.withLock { observers.removeValue(forKey: id) }
    }

    func deliverHostCandidate(_ candidate: String) {
        let handlers = lock.withLock { Array(observers.values) }
        for handler in handlers {
            handler(candidate)
        }
    }
}
