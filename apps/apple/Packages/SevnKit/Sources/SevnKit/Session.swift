import Combine
import Foundation
import SevnContracts

public struct SevnNotification: Equatable, Sendable {
    public let botID: String
    public let agentID: String
    public let title: String
    public let body: String
    public let priority: String

    public init(botID: String, agentID: String, title: String, body: String, priority: String) {
        self.botID = botID
        self.agentID = agentID
        self.title = title
        self.body = body
        self.priority = priority
    }
}

/// A sync that ended because the connection is reconnecting or the session stopped;
/// callers must keep the live reconnect loop instead of treating it as a fatal error.
public struct SyncAbortedError: Error, Equatable, Sendable {
    public let reason: String

    public init(reason: String) {
        self.reason = reason
    }

    /// The banner message for a failed `Session.start()`: recoverable reconnect aborts
    /// return nil so the chat view does not keep a stale sync-abort error after recovery.
    public static func startErrorMessage(for error: Error) -> String? {
        if error is SyncAbortedError { return nil }
        return String(describing: error)
    }
}

/// The app's one host session: durable event log + live protocol connection (D5).
@MainActor
public final class Session: ObservableObject {
    /// Stable identity for this Session object (not the host id); SwiftUI uses it to
    /// recreate per-session state when a host gets a fresh Session.
    public let instanceID = UUID()
    public let connection: any Connection
    public let eventLog: EventLog
    public let calls: Calls
    public let hostName: String

    @Published public private(set) var status: ConnectionStatus = .idle
    @Published public private(set) var bots: [BotRecord] = []
    @Published public private(set) var agentsByBot: [String: [AgentRecord]] = [:]
    @Published public private(set) var messagesByThread: [String: [MessageRecord]] = [:]
    @Published public private(set) var pending: [PendingRecord] = []
    @Published public private(set) var surfaces: [String: [JSONObject]] = [:]
    @Published public private(set) var streaming: [String: String] = [:]
    private var surfaceVersions: [String: Int] = [:]
    @Published public private(set) var lastSeq: Int = 0
    private var bufferedSeqs: Set<Int> = []
    private var replayBarrier: (from: Int, through: Int, continuation: CheckedContinuation<Void, Error>)?
    @Published public private(set) var lastError: String?
    @Published public private(set) var hostInfo: SystemInfoResult?
    @Published public private(set) var secretReceipts: [String: String] = [:]
    @Published public private(set) var notifications: [SevnNotification] = []
    @Published public private(set) var waitingQuestions: [FleetWaiting] = []
    /// Latest ``computer.action`` event payload per bot (plan 0075 D7).
    @Published public private(set) var computerActivity: [String: JSONObject] = [:]
    /// Open ``screen.session`` payloads by session id (plan 0075 D6 indicator).
    @Published public private(set) var screenSessions: [String: JSONObject] = [:]
    public var onNotification: ((SevnNotification) -> Void)?

    public var computerActivityPublisher: AnyPublisher<[String: JSONObject], Never> {
        $computerActivity.eraseToAnyPublisher()
    }

    public var agentsPublisher: AnyPublisher<[String: [AgentRecord]], Never> {
        $agentsByBot.eraseToAnyPublisher()
    }

    private let clock: () -> Date
    private let replayTimeout: Duration
    private var lastLiveMicroseconds: Int64 = 0

    private var updateTask: Task<Void, Never>?
    private var started = false
    private var startsInProgress = 0
    private var syncing = false
    private var syncEpoch = 0
    /// Counts the times a host reset or resync moved `lastSeq` back.
    private var cursorResets = 0
    private var syncAbortReason: String?
    private var pendingRefresh = false
    /// Bumped by every welcome: a new one means the host dropped this client's screen views.
    @Published public private(set) var welcomeCount = 0
    private var firstWelcomeProcessed = false
    private var welcomeWaiters: [UUID: CheckedContinuation<Void, Never>] = [:]
    private var welcomeAborted = false
    private var eventBufferDepth = 0
    private var bufferedEvents: [(seq: Int, kind: String, data: JSONObject)] = []
    private var persistenceFailed = false
    private var persistenceRecoveryTask: Task<Void, Never>?

    public init(
        connection: any Connection,
        eventLog: EventLog,
        hostName: String = "This Mac",
        clock: @escaping () -> Date = Date.init,
        replayTimeout: Duration = .seconds(30)
    ) {
        self.connection = connection
        self.eventLog = eventLog
        self.calls = Calls(connection: connection)
        self.hostName = hostName
        self.clock = clock
        self.replayTimeout = replayTimeout
        reloadFromLog()
    }

    public convenience init(
        profile: HostProfile,
        eventLog: EventLog,
        hostName: String? = nil
    ) {
        let connection = WebSocketConnection(profile: profile)
        self.init(
            connection: connection,
            eventLog: eventLog,
            hostName: hostName ?? profile.name
        )
    }

    // MARK: - Persisted projections

    public func reloadFromLog() {
        bots = (try? eventLog.bots()) ?? []
        agentsByBot = [:]
        for agent in ((try? eventLog.agents()) ?? []) {
            agentsByBot[agent.bot_id, default: []].append(agent)
        }
        for key in agentsByBot.keys {
            agentsByBot[key]?.sort { $0.created_at < $1.created_at }
        }
        messagesByThread = [:]
        for message in ((try? eventLog.messages()) ?? []) {
            messagesByThread[message.thread_id, default: []].append(message)
        }
        for key in messagesByThread.keys {
            messagesByThread[key]?.sort { left, right in
                if left.created_at != right.created_at { return left.created_at < right.created_at }
                return left.id < right.id
            }
        }
        pending = (try? eventLog.pending()) ?? []
        surfaces = (try? eventLog.surfaces()) ?? [:]
        surfaceVersions = [:]
        lastSeq = (try? eventLog.lastSeq()) ?? 0
        streaming = [:]
        waitingQuestions = []
        computerActivity = [:]
        screenSessions = [:]
    }

    // MARK: - Lifecycle

    public func start() async throws {
        startsInProgress += 1
        defer { startsInProgress -= 1 }
        if !started {
            started = true
            welcomeAborted = false
            persistenceFailed = false
            let stream = await connection.updates()
            updateTask = Task { @MainActor [weak self] in
                for await update in stream {
                    await self?.handle(update)
                }
            }
        }
        do {
            try await connection.connect()
        } catch {
            if let connectionError = error as? ConnectionError,
               connectionError == .unauthorized || connectionError == .incompatible
               || connectionError.isConfiguration {
                await stop()
            }
            throw error
        }
        do {
            try await waitForFirstWelcome()
        } catch {
            await stop()
            throw error
        }
        do {
            try await refreshAndSync()
        } catch let error as SyncAbortedError {
            // Reconnect, new-welcome and stop aborts keep the live update task in charge
            // of the next refresh; only non-abort initial sync failures tear down.
            throw error
        } catch is CancellationError {
            // Caller cancellation keeps the live connection usable for a manual refresh.
            throw CancellationError()
        } catch {
            await stop()
            throw error
        }
    }

    private func waitForFirstWelcome() async throws {
        if firstWelcomeProcessed { return }
        if welcomeAborted { throw ConnectionError.closed }
        let waiterID = UUID()
        try await withTaskCancellationHandler {
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                if firstWelcomeProcessed || welcomeAborted || Task.isCancelled {
                    continuation.resume()
                    return
                }
                welcomeWaiters[waiterID] = continuation
            }
            if Task.isCancelled {
                throw CancellationError()
            }
            if welcomeAborted || !started {
                throw ConnectionError.closed
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.cancelWelcomeWaiter(waiterID)
            }
        }
    }

    private func cancelWelcomeWaiter(_ id: UUID) {
        if let waiter = welcomeWaiters.removeValue(forKey: id) {
            waiter.resume()
        }
    }

    public func stop() async {
        updateTask?.cancel()
        updateTask = nil
        started = false
        firstWelcomeProcessed = false
        welcomeCount = 0
        welcomeAborted = true
        let waiters = welcomeWaiters
        welcomeWaiters = [:]
        for waiter in waiters.values { waiter.resume() }
        persistenceRecoveryTask?.cancel()
        persistenceRecoveryTask = nil
        persistenceFailed = false
        syncEpoch += 1
        syncing = false
        pendingRefresh = false
        syncAbortReason = "stopped"
        eventBufferDepth = 0
        bufferedEvents.removeAll()
        bufferedSeqs.removeAll()
        if let barrier = replayBarrier {
            replayBarrier = nil
            barrier.continuation.resume(throwing: SyncAbortedError(reason: "stopped"))
        }
        computerActivity = [:]
        screenSessions = [:]
        await connection.close()
        status = .closed
    }

    private func handle(_ update: ConnectionUpdate) async {
        switch update {
        case .status(let next):
            status = next
            if next == .connected {
                lastError = nil
            } else {
                screenSessions = [:]
                computerActivity = [:]
                if syncing {
                    abortActiveSync(reason: "connection \(next.rawValue)")
                }
            }
            if started && firstWelcomeProcessed,
               let fallback = Self.terminalStatusMessage(next) {
                let detail = await connection.lastTerminalError()?.errorDescription
                let message = detail.flatMap { $0.isEmpty ? nil : $0 } ?? fallback
                await stop()
                lastError = message
            }
        case .frame(let frame):
            await handle(frame: frame)
        }
    }

    private static func terminalStatusMessage(_ status: ConnectionStatus) -> String? {
        switch status {
        case .unauthorized:
            return "Host rejected the token (unauthorized). Start the host again to retry."
        case .incompatible:
            return "Host protocol is incompatible with this version of the app."
        case .configuration:
            return "Host configuration error. Check the host token and try again."
        default:
            return nil
        }
    }

    private func handle(frame: ProtocolFrame) async {
        switch frame {
        case .welcome(let welcome):
            let isFirst = !firstWelcomeProcessed
            screenSessions = [:]
            computerActivity = [:]
            if syncing {
                abortActiveSync(reason: "new welcome")
                pendingRefresh = true
            }
            if isFirst {
                firstWelcomeProcessed = true
                // First welcome on a fresh local log: snapshots already hold current state,
                // so start catch-up at the host head instead of replaying retained history.
                if lastSeq == 0 && welcome.host_seq > 0 {
                    lastSeq = welcome.host_seq
                }
                let waiters = welcomeWaiters
                welcomeWaiters = [:]
                for waiter in waiters.values { waiter.resume() }
            }
            welcomeCount += 1
            status = .connected
            // A running start() syncs after the first welcome itself; a failed one never will.
            if (!isFirst || startsInProgress == 0) && !syncing {
                Task { @MainActor [weak self] in
                    try? await self?.refreshAndSync()
                }
            }
        case .evt(let event):
            await ingest(seq: event.s, kind: event.k, data: event.d)
        case .tick(let tick):
            await applyTick(kind: tick.k, data: tick.d)
        case .res:
            break
        default:
            break
        }
    }

    // MARK: - Snapshots and sync.since

    public func refreshAndSync() async throws {
        if syncing { return }
        syncing = true
        persistenceFailed = false
        syncEpoch += 1
        let epoch = syncEpoch
        syncAbortReason = nil
        let baselineCursor = lastSeq
        beginEventBuffering(epoch: epoch)
        defer { finishSync(epoch: epoch) }
        do {
            try ensureSyncActive(epoch)
            try await loadSnapshots(epoch: epoch)
            try await syncSinceLoop(startingAt: baselineCursor, epoch: epoch)
            try ensureSyncActive(epoch)
        } catch {
            let normalized = normalizedSyncError(error)
            if epoch == syncEpoch {
                endEventBufferingAndDiscard(epoch: epoch)
                if !(normalized is SyncAbortedError) && !(normalized is CancellationError) {
                    lastError = String(describing: error)
                }
            }
            throw normalized
        }
        if epoch == syncEpoch {
            await endEventBufferingAndFlush(epoch: epoch)
            if epoch == syncEpoch && !persistenceFailed {
                lastError = nil
            }
        }
    }

    private func finishSync(epoch: Int) {
        guard epoch == syncEpoch else { return }
        syncing = false
        let shouldRefresh = pendingRefresh && started && status == .connected
        pendingRefresh = false
        if shouldRefresh {
            Task { @MainActor [weak self] in
                try? await self?.refreshAndSync()
            }
        }
    }

    private func ensureSyncActive(_ epoch: Int) throws {
        if Task.isCancelled {
            throw CancellationError()
        }
        guard epoch == syncEpoch else {
            throw SyncAbortedError(reason: "canceled")
        }
        if let reason = syncAbortReason {
            throw SyncAbortedError(reason: reason)
        }
    }

    /// A socket failure during sync must keep the live update task in charge instead of
    /// tearing down the reconnect loop from `start()`, even if the status update has not
    /// reached this session yet.
    private func normalizedSyncError(_ error: Error) -> Error {
        if error is SyncAbortedError || error is CancellationError { return error }
        guard Self.isTransportError(error) else { return error }
        return SyncAbortedError(reason: syncAbortReason ?? "transport error")
    }

    private static func isTransportError(_ error: Error) -> Bool {
        if error is TransportClosed { return true }
        guard let connectionError = error as? ConnectionError else { return false }
        switch connectionError {
        case .notConnected, .closed, .transport:
            return true
        case .unauthorized, .incompatible, .configuration, .timeout:
            return false
        }
    }

    private func abortActiveSync(reason: String) {
        guard syncing else { return }
        if syncAbortReason == nil {
            syncAbortReason = reason
        }
        if let barrier = replayBarrier {
            replayBarrier = nil
            barrier.continuation.resume(throwing: SyncAbortedError(reason: reason))
        }
    }

    private func beginEventBuffering(epoch: Int) {
        guard epoch == syncEpoch else { return }
        if eventBufferDepth == 0 {
            bufferedEvents.removeAll()
            bufferedSeqs.removeAll()
        }
        eventBufferDepth += 1
    }

    private func endEventBufferingAndFlush(epoch: Int) async {
        guard epoch == syncEpoch else { return }
        eventBufferDepth = max(0, eventBufferDepth - 1)
        guard eventBufferDepth == 0 else { return }
        // Keep the gate closed while projections await RPCs: live events arriving during
        // the drain must queue behind older buffered events and apply strictly in seq order.
        eventBufferDepth = 1
        while epoch == syncEpoch {
            let events = bufferedEvents.sorted { $0.seq < $1.seq }
            bufferedEvents = []
            bufferedSeqs.removeAll()
            if events.isEmpty { break }
            var failed = false
            for event in events {
                guard epoch == syncEpoch else { return }
                let persisted = await persistAndProject(
                    seq: event.seq,
                    kind: event.kind,
                    data: event.data
                )
                if !persisted {
                    failed = true
                    break
                }
            }
            if failed {
                bufferedEvents.removeAll()
                bufferedSeqs.removeAll()
                break
            }
        }
        guard epoch == syncEpoch else { return }
        eventBufferDepth = 0
    }

    private func endEventBufferingAndDiscard(epoch: Int) {
        guard epoch == syncEpoch else { return }
        eventBufferDepth = max(0, eventBufferDepth - 1)
        guard eventBufferDepth == 0 else { return }
        bufferedEvents.removeAll()
        bufferedSeqs.removeAll()
        if let barrier = replayBarrier {
            replayBarrier = nil
            barrier.continuation.resume(
                throwing: SyncAbortedError(reason: syncAbortReason ?? "discarded")
            )
        }
    }

    private func loadSnapshots(epoch: Int) async throws {
        beginEventBuffering(epoch: epoch)
        do {
            let listed = try await calls.botsList()
            try ensureSyncActive(epoch)
            bots = listed
            try eventLog.saveBots(listed)
            var nextAgents: [String: [AgentRecord]] = [:]
            var allMessages: [String: MessageRecord] = [:]
            for bot in listed {
                let botAgents = try await calls.agentsList(botID: bot.id)
                try ensureSyncActive(epoch)
                nextAgents[bot.id] = botAgents.sorted { $0.created_at < $1.created_at }
                var cursor: String?
                var seenCursors = Set<String>()
                while true {
                    let page = try await calls.messagesList(botID: bot.id, cursor: cursor)
                    try ensureSyncActive(epoch)
                    for message in page.messages {
                        allMessages[message.id] = message
                    }
                    guard let next = page.next_cursor, !next.isEmpty,
                          seenCursors.insert(next).inserted else {
                        break
                    }
                    cursor = next
                }
            }
            var nextMessages: [String: [MessageRecord]] = [:]
            for message in allMessages.values {
                nextMessages[message.thread_id, default: []].append(message)
            }
            for key in nextMessages.keys {
                nextMessages[key]?.sort { left, right in
                    if left.created_at != right.created_at { return left.created_at < right.created_at }
                    return left.id < right.id
                }
            }
            agentsByBot = nextAgents
            messagesByThread = nextMessages
            try eventLog.saveAgents(nextAgents.values.flatMap { $0 })
            try eventLog.saveMessages(Array(allMessages.values))
            var nextSurfaces: [String: [JSONObject]] = [:]
            var nextVersions: [String: Int] = [:]
            for message in allMessages.values {
                for part in message.parts where part["type"] == "ui_surface" {
                    guard let surfaceID = part["surface_id"],
                          let raw = part["messages"],
                          let state = Self.decodeSurfaceState(raw) else {
                        continue
                    }
                    let version = Int(part["version"] ?? "") ?? 1
                    if version < (nextVersions[surfaceID] ?? -1) { continue }
                    nextSurfaces[surfaceID] = state
                    nextVersions[surfaceID] = version
                }
            }
            surfaces = nextSurfaces
            surfaceVersions = nextVersions
            try eventLog.replaceSurfaces(nextSurfaces)
            pending = try await calls.pendingList()
            try ensureSyncActive(epoch)
            try eventLog.savePending(pending)
            await refreshQuestions()
            try ensureSyncActive(epoch)
            if let info = try? await calls.systemInfo() {
                try ensureSyncActive(epoch)
                hostInfo = info
                // Events only report changes; this restores the indicator for views that
                // were already open. Buffered events apply on top of it.
                screenSessions = Self.activeScreenSessions(info)
            }
        } catch {
            await endEventBufferingAndFlush(epoch: epoch)
            throw error
        }
        await endEventBufferingAndFlush(epoch: epoch)
    }

    private static func activeScreenSessions(_ info: SystemInfoResult) -> [String: JSONObject] {
        var active: [String: JSONObject] = [:]
        for item in info.screen_sessions {
            active[item.session_id] = [
                "session_id": .string(item.session_id),
                "bot_id": .string(item.bot_id),
                "source": .string(item.source.rawValue),
                "mode": .string(item.mode.rawValue),
                "control": .bool(item.control),
                "open": .bool(true),
            ]
        }
        return active
    }

    /// Re-read `user.ask` questions from `fleet.overview` (pending.list returns only approvals).
    public func refreshQuestions() async {
        guard let fleet = try? await calls.fleetOverview() else { return }
        waitingQuestions = fleet.waiting.filter { $0.kind == "question" }
    }

    private static func decodeSurfaceState(_ raw: String) -> [JSONObject]? {
        guard let value = try? JSONDecoder().decode(JSONValue.self, from: Data(raw.utf8)),
              let array = value.arrayValue else {
            return nil
        }
        return array.compactMap { $0.objectValue }
    }

    private func syncSinceLoop(startingAt startCursor: Int, epoch: Int) async throws {
        var cursor = startCursor
        while true {
            try ensureSyncActive(epoch)
            do {
                let requestCursor = cursor
                let page = try await calls.syncSince(seq: cursor, limit: 200)
                try ensureSyncActive(epoch)
                if page.host_seq < requestCursor {
                    // The host database was reset/recreated while our cache kept the old seq.
                    try? eventLog.clearAll()
                    bots = []
                    agentsByBot = [:]
                    messagesByThread = [:]
                    pending = []
                    surfaces = [:]
                    surfaceVersions = [:]
                    streaming = [:]
                    waitingQuestions = []
                    computerActivity = [:]
                    screenSessions = [:]
                    bufferedEvents.removeAll()
                    bufferedSeqs.removeAll()
                    lastSeq = 0
                    cursorResets += 1
                    await connection.resetLastSeq(to: 0)
                    cursor = 0
                    try await loadSnapshots(epoch: epoch)
                    continue
                }
                if page.next_seq > cursor {
                    try await waitForReplayFrames(
                        from: cursor + 1,
                        through: page.next_seq,
                        epoch: epoch
                    )
                }
                try ensureSyncActive(epoch)
                if page.more && page.next_seq > cursor {
                    cursor = page.next_seq
                    continue
                }
                await connection.setLastSeq(lastSeq)
                return
            } catch let rpc as ProtocolRPCError where rpc.code == "resync_required" {
                try ensureSyncActive(epoch)
                let minSeq = rpc.data?["min_seq"]?.intValue ?? 1
                let reset = max(0, minSeq - 1)
                beginEventBuffering(epoch: epoch)
                try? eventLog.clearAll()
                bots = []
                agentsByBot = [:]
                messagesByThread = [:]
                pending = []
                surfaces = [:]
                surfaceVersions = [:]
                streaming = [:]
                waitingQuestions = []
                computerActivity = [:]
                screenSessions = [:]
                lastSeq = reset
                cursorResets += 1
                bufferedEvents.removeAll { $0.seq <= reset }
                bufferedSeqs = bufferedSeqs.filter { $0 > reset }
                await connection.resetLastSeq(to: reset)
                cursor = reset
                do {
                    try await loadSnapshots(epoch: epoch)
                } catch {
                    await endEventBufferingAndFlush(epoch: epoch)
                    throw error
                }
                await endEventBufferingAndFlush(epoch: epoch)
                try ensureSyncActive(epoch)
            }
        }
    }

    // MARK: - Durable events

    private func ingest(seq: Int, kind: String, data: JSONObject) async {
        if eventBufferDepth > 0 {
            bufferedEvents.append((seq, kind, data))
            bufferedSeqs.insert(seq)
            checkReplayBarrier()
            return
        }
        if persistenceFailed { return }
        _ = await persistAndProject(seq: seq, kind: kind, data: data)
    }

    @discardableResult
    private func persistAndProject(seq: Int, kind: String, data: JSONObject) async -> Bool {
        let inserted: Bool
        do {
            inserted = try eventLog.append(seq: seq, kind: kind, data: data)
        } catch {
            handlePersistenceFailure(error, seq: seq)
            return false
        }
        guard inserted else { return true }
        let resets = cursorResets
        if seq > lastSeq {
            await connection.setLastSeq(seq)
        }
        await applyProjection(kind: kind, data: data)
        // Publish the cursor last: both calls above can suspend, and an observer that sees
        // this event's number must also see its effect. A reset meanwhile wins.
        if seq > lastSeq, resets == cursorResets {
            lastSeq = seq
        }
        return true
    }

    private func handlePersistenceFailure(_ error: Error, seq: Int) {
        persistenceFailed = true
        lastError = "Could not save event \(seq): \(error.localizedDescription)"
        schedulePersistenceRecovery()
    }

    private func schedulePersistenceRecovery() {
        guard started, persistenceRecoveryTask == nil else { return }
        persistenceRecoveryTask = Task { @MainActor [weak self] in
            guard let self else { return }
            try? await Task.sleep(for: .milliseconds(100))
            while self.syncing && self.started && !Task.isCancelled {
                try? await Task.sleep(for: .milliseconds(10))
            }
            if self.started && !Task.isCancelled {
                do {
                    try await self.refreshAndSync()
                } catch {
                    self.persistenceFailed = true
                    self.lastError = String(describing: error)
                }
            }
            self.persistenceRecoveryTask = nil
            if self.persistenceFailed && self.started {
                self.schedulePersistenceRecovery()
            }
        }
    }

    private static func hasSeqRange(
        _ received: Set<Int>,
        from: Int,
        through: Int
    ) -> Bool {
        guard from <= through else { return true }
        for seq in from...through where !received.contains(seq) {
            return false
        }
        return true
    }

    private func waitForReplayFrames(from: Int, through: Int, epoch: Int) async throws {
        try ensureSyncActive(epoch)
        guard !Self.hasSeqRange(bufferedSeqs, from: from, through: through) else { return }
        let timeout = replayTimeout
        let timeoutTask = Task { @MainActor [weak self] in
            do {
                try await Task.sleep(for: timeout)
            } catch {
                return
            }
            guard let self, !Task.isCancelled else { return }
            self.timeoutReplayBarrier(from: from, through: through)
        }
        defer { timeoutTask.cancel() }
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                guard epoch == syncEpoch, !Task.isCancelled, syncAbortReason == nil else {
                    continuation.resume()
                    return
                }
                replayBarrier = (from, through, continuation)
                if Self.hasSeqRange(bufferedSeqs, from: from, through: through) {
                    replayBarrier = nil
                    continuation.resume()
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.abortActiveSync(reason: "canceled")
            }
        }
        try ensureSyncActive(epoch)
    }

    private func timeoutReplayBarrier(from: Int, through: Int) {
        guard let barrier = replayBarrier,
              barrier.from == from,
              barrier.through == through else { return }
        replayBarrier = nil
        barrier.continuation.resume(throwing: ConnectionError.timeout)
    }

    private func checkReplayBarrier() {
        guard let barrier = replayBarrier,
              Self.hasSeqRange(
                bufferedSeqs,
                from: barrier.from,
                through: barrier.through
              ) else {
            return
        }
        replayBarrier = nil
        barrier.continuation.resume()
    }

    private static func applyBotUpdate(_ data: JSONObject, to bot: inout BotRecord) {
        if let value = data["name"]?.stringValue { bot.name = value }
        if let value = data["title"]?.stringValue { bot.title = value }
        if let value = data["scope"]?.stringValue { bot.scope = value }
        if let value = data["instructions"]?.stringValue { bot.instructions = value }
        if let value = data["avatar"]?.stringValue { bot.avatar = value }
        if let value = data["runtime"]?.stringValue { bot.runtime = value }
        if let value = data["model"]?.stringValue { bot.model = value }
        if let value = data["updated_at"]?.stringValue { bot.updated_at = value }
        if let value = data["workspace_path"]?.stringValue { bot.workspace_path = value }
        applyOptionalString(data["effort"], to: &bot.effort)
        applyOptionalString(data["folder_id"], to: &bot.folder_id)
        applyOptionalString(data["backup_model"], to: &bot.backup_model)
        applyOptionalString(data["backup_runtime"], to: &bot.backup_runtime)
        applyEnum(data["access"], to: &bot.access)
        applyEnum(data["approval_policy"], to: &bot.approval_policy)
        applyEnum(data["network"], to: &bot.network)
        if let value = data["paused"]?.boolValue { bot.paused = value }
        if let value = data["can_create_bots"]?.boolValue { bot.can_create_bots = value }
        if let value = data["notifications"]?.boolValue { bot.notifications = value }
        if let value = data["reply_aloud"]?.boolValue { bot.reply_aloud = value }
        if let value = data["computer_use"]?.boolValue { bot.computer_use = value }
        if let value = data["browser_enabled"]?.boolValue { bot.browser_enabled = value }
    }

    private static func applyOptionalString(_ raw: JSONValue?, to field: inout String?) {
        guard let raw else { return }
        if raw == .null {
            field = nil
        } else if let value = raw.stringValue {
            field = value
        }
    }

    private static func applyEnum<T: RawRepresentable>(
        _ raw: JSONValue?,
        to field: inout T
    ) where T.RawValue == String {
        guard let value = raw?.stringValue, let parsed = T(rawValue: value) else { return }
        field = parsed
    }

    private func applyProjection(kind: String, data: JSONObject) async {
        switch kind {
        case "bot.updated":
            guard let botID = data["bot_id"]?.stringValue else { return }
            if let index = bots.firstIndex(where: { $0.id == botID }) {
                var bot = bots[index]
                Self.applyBotUpdate(data, to: &bot)
                bots[index] = bot
                try? eventLog.upsertBot(bot)
            } else if let fetched = try? await calls.botsGet(botID: botID) {
                bots.append(fetched)
                try? eventLog.upsertBot(fetched)
            }
        case "bot.deleted":
            if let botID = data["bot_id"]?.stringValue ?? data["id"]?.stringValue {
                let deletedAgentIDs = Set((agentsByBot[botID] ?? []).map(\.id))
                bots.removeAll { $0.id == botID }
                agentsByBot.removeValue(forKey: botID)
                if !deletedAgentIDs.isEmpty {
                    for threadID in Array(messagesByThread.keys) {
                        guard var list = messagesByThread[threadID] else { continue }
                        list.removeAll { deletedAgentIDs.contains($0.agent_id) }
                        if list.isEmpty {
                            messagesByThread.removeValue(forKey: threadID)
                        } else {
                            messagesByThread[threadID] = list
                        }
                    }
                }
                try? eventLog.deleteBot(botID)
            }
        case "agent.updated":
            guard let agentID = data["agent_id"]?.stringValue else { return }
            if let botID = agentsByBot.first(where: { $0.value.contains(where: { $0.id == agentID }) })?.key {
                if var list = agentsByBot[botID], let index = list.firstIndex(where: { $0.id == agentID }) {
                    var agent = list[index]
                    if let value = data["status"]?.stringValue, let parsed = AgentStatus(rawValue: value) {
                        agent.status = parsed
                    }
                    if let value = data["runtime"]?.stringValue {
                        agent.runtime = value
                    }
                    list[index] = agent
                    agentsByBot[botID] = list
                    try? eventLog.upsertAgent(agent)
                }
            } else if let fetched = try? await calls.agentsGet(agentID: agentID) {
                insertAgent(fetched)
            }
        case "message.created":
            let messageID = data["message_id"]?.stringValue ?? data["id"]?.stringValue
            let existing = messageID.flatMap { findMessage(id: $0) }
            let fallbackCreatedAt = existing?.created_at ?? liveMessageTimestamp()
            guard var message = Self.messageRecord(
                from: data,
                fallbackCreatedAt: fallbackCreatedAt
            ) else { return }
            if let existing {
                // A reconnect snapshot may already hold this message in its corrected lane;
                // replaying the older creation event must not duplicate or revert it.
                message.thread_id = existing.thread_id
                message.agent_id = existing.agent_id
                message.created_at = existing.created_at
            }
            let knownAgent = await ensureAgentKnown(agentID: message.agent_id)
            if message.author.isEmpty && message.role != "user" {
                if let botID = knownAgent?.bot_id {
                    message.author = botID
                } else if let botID = agentsByBot.first(where: { entry in
                    entry.value.contains(where: { $0.id == message.agent_id })
                })?.key {
                    message.author = botID
                } else if let existing, !existing.author.isEmpty {
                    message.author = existing.author
                }
            }
            var list = messagesByThread[message.thread_id] ?? []
            if let index = list.firstIndex(where: { $0.id == message.id }) {
                list[index] = message
            } else {
                list.append(message)
            }
            list.sort { left, right in
                if left.created_at != right.created_at { return left.created_at < right.created_at }
                return left.id < right.id
            }
            messagesByThread[message.thread_id] = list
            try? eventLog.upsertMessage(message)
            for part in message.parts where part["type"] == "ui_surface" {
                if let surfaceID = part["surface_id"], let raw = part["messages"] {
                    let version = Int(part["version"] ?? "") ?? 1
                    await applySurfaceSnapshot(surfaceID: surfaceID, version: version, rawMessages: raw)
                }
            }
        case "route.corrected":
            guard let messageID = data["message_id"]?.stringValue,
                  let agentID = data["agent_id"]?.stringValue else { return }
            if let target = await ensureAgentKnown(agentID: agentID) {
                moveMessage(messageID, to: target)
            }
        case "pending.created":
            let listed = (try? await calls.pendingList()) ?? pending
            pending = listed
            try? eventLog.savePending(listed)
            await refreshQuestions()
        case "pending.resolved":
            if let pendingID = data["pending_id"]?.stringValue ?? data["id"]?.stringValue {
                pending.removeAll { $0.id == pendingID }
                waitingQuestions.removeAll { $0.id == pendingID }
                try? eventLog.removePending(pendingID)
            }
        case "ui.surface":
            guard let surfaceID = data["surface_id"]?.stringValue else { return }
            let version = data["version"]?.intValue ?? 1
            if let known = surfaceVersions[surfaceID], version <= known { return }
            if let array = data["messages"]?.arrayValue {
                let messages = array.compactMap { $0.objectValue }
                if version == 1 {
                    surfaces[surfaceID] = messages
                } else {
                    surfaces[surfaceID, default: []].append(contentsOf: messages)
                }
                surfaceVersions[surfaceID] = version
                try? eventLog.upsertSurface(surfaceID: surfaceID, state: surfaces[surfaceID] ?? [])
            } else if let raw = data["messages"]?.stringValue {
                await applySurface(surfaceID: surfaceID, version: version, rawMessages: raw)
            }
        case "secret.saved":
            if let name = data["name"]?.stringValue {
                let status = data["status"]?.stringValue ?? "saved"
                secretReceipts[name] = status
            }
        case "computer.action":
            if let botID = data["bot_id"]?.stringValue {
                computerActivity[botID] = data
            }
        case "screen.session":
            if let sessionID = data["session_id"]?.stringValue {
                if data["open"]?.boolValue == false {
                    screenSessions.removeValue(forKey: sessionID)
                } else {
                    screenSessions[sessionID] = data
                }
            }
        case "notify":
            let notification = SevnNotification(
                botID: data["bot_id"]?.stringValue ?? "",
                agentID: data["agent_id"]?.stringValue ?? "",
                title: data["title"]?.stringValue ?? "sevn",
                body: data["body"]?.stringValue ?? "",
                priority: data["priority"]?.stringValue ?? "normal"
            )
            notifications.append(notification)
            onNotification?(notification)
        case "turn.started":
            if let agentID = data["agent_id"]?.stringValue {
                _ = await ensureAgentKnown(agentID: agentID)
                if let raw = data["status"]?.stringValue,
                   let parsed = AgentStatus(rawValue: raw) {
                    updateAgentStatus(id: agentID, status: parsed)
                }
                streaming[agentID] = ""
            }
        case "turn.finished":
            if let agentID = data["agent_id"]?.stringValue {
                streaming.removeValue(forKey: agentID)
            }
        default:
            break
        }
    }

    private func applySurface(surfaceID: String, version: Int, rawMessages: String) async {
        if let known = surfaceVersions[surfaceID], version <= known { return }
        guard let messages = Self.decodeSurfaceState(rawMessages) else { return }
        if version == 1 {
            surfaces[surfaceID] = messages
        } else {
            surfaces[surfaceID, default: []].append(contentsOf: messages)
        }
        surfaceVersions[surfaceID] = version
        try? eventLog.upsertSurface(surfaceID: surfaceID, state: surfaces[surfaceID] ?? [])
    }

    private func applySurfaceSnapshot(
        surfaceID: String,
        version: Int,
        rawMessages: String
    ) async {
        if let known = surfaceVersions[surfaceID], version < known { return }
        guard let messages = Self.decodeSurfaceState(rawMessages) else { return }
        surfaces[surfaceID] = messages
        surfaceVersions[surfaceID] = max(version, surfaceVersions[surfaceID] ?? version)
        try? eventLog.upsertSurface(surfaceID: surfaceID, state: messages)
    }

    private func applyTick(kind: String, data: JSONObject) async {
        switch kind {
        case "turn.delta":
            if let agentID = data["agent_id"]?.stringValue,
               let text = data["text"]?.stringValue {
                await ensureAgentKnown(agentID: agentID)
                streaming[agentID, default: ""] += text
            } else if let turnID = data["turn_id"]?.stringValue,
                      let text = data["text"]?.stringValue {
                streaming[turnID, default: ""] += text
            }
        case "turn.finished":
            if let agentID = data["agent_id"]?.stringValue {
                streaming.removeValue(forKey: agentID)
            }
        default:
            break
        }
    }

    private func existingAgent(id: String) -> AgentRecord? {
        for list in agentsByBot.values {
            if let found = list.first(where: { $0.id == id }) { return found }
        }
        return nil
    }

    private func updateAgentStatus(id: String, status: AgentStatus) {
        guard let botID = agentsByBot.first(where: { entry in
                  entry.value.contains(where: { $0.id == id })
              })?.key,
              var list = agentsByBot[botID],
              let index = list.firstIndex(where: { $0.id == id }) else {
            return
        }
        guard list[index].status != status else { return }
        list[index].status = status
        agentsByBot[botID] = list
        try? eventLog.upsertAgent(list[index])
    }

    private func insertAgent(_ agent: AgentRecord) {
        var list = agentsByBot[agent.bot_id] ?? []
        if let index = list.firstIndex(where: { $0.id == agent.id }) {
            list[index] = agent
        } else {
            list.append(agent)
        }
        list.sort { $0.created_at < $1.created_at }
        agentsByBot[agent.bot_id] = list
        try? eventLog.upsertAgent(agent)
    }

    @discardableResult
    private func ensureAgentKnown(agentID: String) async -> AgentRecord? {
        guard !agentID.isEmpty else { return nil }
        if let existing = existingAgent(id: agentID) { return existing }
        guard let fetched = try? await calls.agentsGet(agentID: agentID) else { return nil }
        insertAgent(fetched)
        return fetched
    }

    private func findMessage(id: String) -> MessageRecord? {
        for list in messagesByThread.values {
            if let match = list.first(where: { $0.id == id }) {
                return match
            }
        }
        return nil
    }

    private func moveMessage(_ messageID: String, to target: AgentRecord) {
        var moved: MessageRecord?
        for threadID in Array(messagesByThread.keys) {
            guard var list = messagesByThread[threadID],
                  let index = list.firstIndex(where: { $0.id == messageID }) else { continue }
            moved = list.remove(at: index)
            if list.isEmpty {
                messagesByThread.removeValue(forKey: threadID)
            } else {
                messagesByThread[threadID] = list
            }
            break
        }
        guard var message = moved else { return }
        message.agent_id = target.id
        message.thread_id = target.thread_id
        for index in message.parts.indices where message.parts[index]["type"] == "routing" {
            message.parts[index]["title"] = target.title
        }
        var list = messagesByThread[target.thread_id] ?? []
        if let existing = list.firstIndex(where: { $0.id == message.id }) {
            list[existing] = message
        } else {
            list.append(message)
        }
        list.sort { left, right in
            if left.created_at != right.created_at { return left.created_at < right.created_at }
            return left.id < right.id
        }
        messagesByThread[target.thread_id] = list
        try? eventLog.upsertMessage(message)
    }

    private func liveMessageTimestamp() -> String {
        var microseconds = Int64((clock().timeIntervalSince1970 * 1_000_000).rounded(.down))
        if microseconds <= lastLiveMicroseconds {
            microseconds = lastLiveMicroseconds + 1
        }
        lastLiveMicroseconds = microseconds
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        let seconds = Date(timeIntervalSince1970: TimeInterval(microseconds / 1_000_000))
        let fraction = microseconds % 1_000_000
        return formatter.string(from: seconds) + String(format: ".%06lldZ", fraction)
    }

    private static func messageRecord(
        from data: JSONObject,
        fallbackCreatedAt: String
    ) -> MessageRecord? {
        let messageID = data["message_id"]?.stringValue ?? data["id"]?.stringValue
        guard let messageID, !messageID.isEmpty else { return nil }
        let role = data["role"]?.stringValue ?? "assistant"
        var parts: [[String: String]] = []
        if let array = data["parts"]?.arrayValue {
            for item in array {
                guard let object = item.objectValue else { continue }
                var strings: [String: String] = [:]
                for (key, value) in object {
                    if let text = value.stringValue {
                        strings[key] = text
                    } else {
                        strings[key] = value.canonicalString
                    }
                }
                parts.append(strings)
            }
        }
        let agentID = data["agent_id"]?.stringValue ?? ""
        let author = data["author"]?.stringValue ?? (role == "user" ? "user" : "")
        return MessageRecord(
            agent_id: agentID,
            author: author,
            created_at: data["created_at"]?.stringValue ?? fallbackCreatedAt,
            id: messageID,
            parts: parts,
            role: role,
            thread_id: data["thread_id"]?.stringValue ?? "",
            turn_id: data["turn_id"]?.stringValue ?? ""
        )
    }

    // MARK: - Derived views

    public func agents(forBot botID: String) -> [AgentRecord] {
        agentsByBot[botID] ?? []
    }

    public func messages(forThread threadID: String) -> [MessageRecord] {
        messagesByThread[threadID] ?? []
    }

    public func messages(forBot botID: String) -> [MessageRecord] {
        let agentIDs = Set(agents(forBot: botID).map(\.id))
        guard !agentIDs.isEmpty else { return [] }
        var seen = Set<String>()
        var combined: [MessageRecord] = []
        for list in messagesByThread.values {
            for message in list where agentIDs.contains(message.agent_id) {
                if seen.insert(message.id).inserted {
                    combined.append(message)
                }
            }
        }
        return combined.sorted { left, right in
            if left.created_at != right.created_at { return left.created_at < right.created_at }
            return left.id < right.id
        }
    }

    public func messages(forAgent agentID: String) -> [MessageRecord] {
        messagesByThread.values.flatMap { $0 }.filter { $0.agent_id == agentID }.sorted { left, right in
            if left.created_at != right.created_at { return left.created_at < right.created_at }
            return left.id < right.id
        }
    }

    public func pending(forBot botID: String) -> [PendingRecord] {
        let agentIDs = Set(agents(forBot: botID).map(\.id))
        guard !agentIDs.isEmpty else { return [] }
        return pending.filter { agentIDs.contains($0.agent_id) }
    }

    public func streamingText(forBot botID: String) -> String {
        agents(forBot: botID)
            .compactMap { streaming[$0.id] }
            .joined()
    }

    public func surfaces(forBot botID: String) -> [String: [JSONObject]] {
        let surfaceIDs = Set(
            messages(forBot: botID).flatMap { message in
                message.parts.compactMap { part in
                    part["type"] == "ui_surface" ? part["surface_id"] : nil
                }
            }
        )
        guard !surfaceIDs.isEmpty else { return [:] }
        return surfaces.filter { surfaceIDs.contains($0.key) }
    }

    // MARK: - Actions

    /// Replace/insert a bot returned by an RPC in the local projection and durable log.
    public func upsertBot(_ bot: BotRecord) {
        if let index = bots.firstIndex(where: { $0.id == bot.id }) {
            bots[index] = bot
        } else {
            bots.append(bot)
        }
        try? eventLog.upsertBot(bot)
    }

    @discardableResult
    public func createBot(name: String, title: String? = nil) async throws -> BotRecord {
        let bot = try await calls.botsCreate(name: name, title: title)
        if let index = bots.firstIndex(where: { $0.id == bot.id }) {
            bots[index] = bot
        } else {
            bots.append(bot)
        }
        try? eventLog.upsertBot(bot)
        return bot
    }

    @discardableResult
    public func sendMessage(
        botID: String,
        text: String,
        agentID: String? = nil,
        newAgent: Bool = false
    ) async throws -> MessagesSendResult {
        try await calls.messagesSend(
            botID: botID,
            text: text,
            agentID: agentID,
            newAgent: newAgent
        )
    }

    @discardableResult
    public func reroute(
        messageID: String,
        agentID: String? = nil,
        new: Bool = false
    ) async throws -> MessagesRerouteResult {
        let result = try await calls.messagesReroute(
            messageID: messageID,
            agentID: agentID,
            new: new
        )
        if let target = await ensureAgentKnown(agentID: result.agent_id) {
            moveMessage(messageID, to: target)
        }
        return result
    }

    @discardableResult
    public func answerPending(_ pendingID: String, decision: String) async throws -> PendingAnswerResult {
        let result = try await calls.pendingAnswer(pendingID: pendingID, answer: decision)
        pending.removeAll { $0.id == pendingID }
        waitingQuestions.removeAll { $0.id == pendingID }
        try? eventLog.removePending(pendingID)
        return result
    }

    @discardableResult
    public func answerPending(
        _ pendingID: String,
        optionID: String
    ) async throws -> PendingAnswerResult {
        let result = try await calls.pendingAnswer(pendingID: pendingID, optionID: optionID)
        pending.removeAll { $0.id == pendingID }
        waitingQuestions.removeAll { $0.id == pendingID }
        try? eventLog.removePending(pendingID)
        return result
    }

    @discardableResult
    public func answerQuestion(
        pendingID: String,
        optionID: String? = nil,
        text: String? = nil
    ) async throws -> PendingAnswerResult {
        let result = try await calls.pendingAnswer(
            pendingID: pendingID,
            optionID: optionID,
            text: text
        )
        pending.removeAll { $0.id == pendingID }
        waitingQuestions.removeAll { $0.id == pendingID }
        try? eventLog.removePending(pendingID)
        return result
    }

    public func submitSecret(requestID: String, value: String) async throws -> Receipt {
        let receipt = try await calls.secretSubmit(requestID: requestID, value: value)
        secretReceipts[receipt.name] = receipt.status
        return receipt
    }

    @discardableResult
    public func act(
        surfaceID: String,
        action: String,
        data: JSONObject = [:]
    ) async throws -> UiActionResult {
        try await calls.uiAction(surfaceID: surfaceID, action: action, data: data)
    }

    public func loadMemories(botID: String) async throws -> [MemoryRecord] {
        try await calls.memoriesList(botID: botID)
    }

    public func pinMemory(id: String, tier: String) async throws -> MemoryRecord {
        try await calls.memoriesPin(id: id, tier: tier)
    }

    public func deleteMemory(id: String) async throws {
        try await calls.memoriesDelete(id: id)
    }

    public func loadSkills(botID: String) async throws -> [SkillSummary] {
        try await calls.skillsList(botID: botID)
    }

    public func loadSecrets() async throws -> [SecretMetadata] {
        try await calls.secretsList()
    }

    public func loadFleet() async throws -> FleetOverview {
        try await calls.fleetOverview()
    }
}
