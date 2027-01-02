import Foundation
import SevnContracts

/// A sevn-link connection that keeps the Mac app connected through the WebSocket session when
/// the local link sidecar is missing, fails to start, or drops while connected.
///
/// The primary `LinkConnection` is preferred. Its first failure or drop switches the session
/// immediately to the WebSocket fallback so chat and RPC traffic keep working, then retries the
/// primary in the background with increasing waits. It returns to the primary only when no
/// request is in flight and no reply is streaming, carrying `lastSeq` so no events are lost or
/// repeated.
public actor FallbackConnection: Connection {
    private enum Mode {
        case primary
        case fallback
    }

    private enum Side {
        case primary
        case fallback
    }

    private static let fallbackVideoReason =
        "Live screen video is unavailable while connected over the WebSocket fallback. Retrying sevn-link…"

    private let primary: any Connection
    private let fallback: any Connection
    private let retryBaseMillis: UInt64
    private let retryMaxMillis: UInt64
    private let standbyEventLimit: Int

    private var mode: Mode = .primary
    private var currentStatus: ConnectionStatus = .idle
    private var statusWaiters: [UUID: CheckedContinuation<ConnectionStatus, Never>] = [:]
    private var terminalError: ConnectionError?
    private var observers: [UUID: AsyncStream<ConnectionUpdate>.Continuation] = [:]
    private var primaryPumpGeneration = 0
    private var primaryPumpTask: Task<Void, Never>?
    private var fallbackPumpGeneration = 0
    private var fallbackPumpTask: Task<Void, Never>?
    private var connectTask: Task<Void, Error>?
    private var connectTaskID: UUID?
    private var fallbackTask: Task<Void, Error>?
    private var fallbackTaskID: UUID?
    private var retryTask: Task<Void, Never>?
    private var retryGeneration = 0
    private var lastSeq = 0
    private var closing = false
    private var unavailableReason: String?

    private var inFlightOperations = 0
    private var streamingKeys: Set<String> = []
    private var switching = false
    private var switchWaiters: [CheckedContinuation<Void, Never>] = []
    private var primaryStandbyReturned = false
    private var primaryStandbyReady = false
    private var primaryStandbyFailed = false
    private var pendingPrimaryWelcome: ProtocolFrame?
    private var standbyEvents: [(seq: Int, frame: ProtocolFrame)] = []
    /// The newest event the primary has reported; its own stream may lag behind the fallback's.
    private var primarySeq = 0
    /// Ticks carry no seq: those the primary sends before this event were already delivered.
    private var primaryTicksAfterSeq = 0
    private var standbyWaiter: CheckedContinuation<Void, Never>?

    /// Test and embedding seam: drive any two `Connection`s with the same fallback policy.
    public init(
        primary: any Connection,
        fallback: any Connection,
        retryBaseMillis: UInt64 = 500,
        retryMaxMillis: UInt64 = 10_000,
        standbyEventLimit: Int = 256
    ) {
        self.primary = primary
        self.fallback = fallback
        self.retryBaseMillis = retryBaseMillis
        self.retryMaxMillis = max(retryBaseMillis, retryMaxMillis)
        self.standbyEventLimit = max(1, standbyEventLimit)
    }

    /// The Mac app's production transport: `LinkConnection`, falling back to WebSocket.
    public init(
        profile: HostProfile,
        clientName: String = "apple-sevnkit",
        caps: [String] = ["files"],
        video: LinkVideo? = nil,
        linkHandshakeTimeout: Duration = .seconds(2),
        requestTimeout: Duration = .seconds(30),
        retryBaseMillis: UInt64 = 500,
        retryMaxMillis: UInt64 = 10_000,
        standbyEventLimit: Int = 256
    ) {
        let sanitized = caps.filter { $0 != "agui_events" }
        self.primary = LinkConnection(
            profile: profile,
            clientName: clientName,
            caps: sanitized,
            video: video,
            handshakeTimeout: linkHandshakeTimeout,
            requestTimeout: requestTimeout
        )
        self.fallback = WebSocketConnection(
            profile: profile,
            caps: sanitized,
            requestTimeout: requestTimeout
        )
        self.retryBaseMillis = retryBaseMillis
        self.retryMaxMillis = max(retryBaseMillis, retryMaxMillis)
        self.standbyEventLimit = max(1, standbyEventLimit)
    }

    public func status() async -> ConnectionStatus {
        currentStatus
    }

    public func lastTerminalError() async -> ConnectionError? {
        terminalError
    }

    public func liveVideoUnavailableReason() async -> String? {
        mode == .fallback ? unavailableReason : nil
    }

    public func updates() async -> AsyncStream<ConnectionUpdate> {
        let id = UUID()
        return AsyncStream { continuation in
            observers[id] = continuation
            continuation.yield(.status(currentStatus))
            continuation.onTermination = { [weak self] _ in
                Task { await self?.removeObserver(id) }
            }
        }
    }

    private func removeObserver(_ id: UUID) {
        observers.removeValue(forKey: id)
    }

    public func connect() async throws {
        if currentStatus == .connected {
            return
        }
        if closing {
            resetAfterClose()
        }
        if let connectTask {
            try await connectTask.value
            return
        }
        let id = UUID()
        connectTaskID = id
        let task = Task { [weak self] in
            guard let self else { throw ConnectionError.closed }
            try await self.performConnect()
        }
        connectTask = task
        do {
            try await task.value
            if connectTaskID == id {
                connectTask = nil
                connectTaskID = nil
            }
        } catch {
            if connectTaskID == id {
                connectTask = nil
                connectTaskID = nil
            }
            throw error
        }
    }

    /// A closed connection may start again, as `Session.stop()` then `Session.start()` expects.
    private func resetAfterClose() {
        closing = false
        mode = .primary
        retryGeneration += 1
        retryTask?.cancel()
        retryTask = nil
        invalidatePrimaryPump()
        invalidateFallbackPump()
        connectTask?.cancel()
        connectTask = nil
        connectTaskID = nil
        fallbackTask?.cancel()
        fallbackTask = nil
        fallbackTaskID = nil
        switching = false
        let waiters = switchWaiters
        switchWaiters = []
        for waiter in waiters {
            waiter.resume()
        }
        streamingKeys.removeAll()
        primaryTicksAfterSeq = 0
        inFlightOperations = 0
        standbyEvents.removeAll()
        pendingPrimaryWelcome = nil
        primaryStandbyReady = false
        primaryStandbyReturned = false
        primaryStandbyFailed = false
        signalStandbyWait()
        terminalError = nil
        unavailableReason = nil
    }

    private func performConnect() async throws {
        if closing {
            throw ConnectionError.closed
        }
        if Task.isCancelled {
            throw CancellationError()
        }
        setStatus(.connecting)
        if mode == .primary {
            await startPump(for: .primary)
            if closing {
                throw ConnectionError.closed
            }
            if Task.isCancelled {
                throw CancellationError()
            }
            do {
                try await primary.connect()
            } catch {
                if closing {
                    throw ConnectionError.closed
                }
                if Task.isCancelled {
                    throw CancellationError()
                }
                if mode == .primary {
                    await switchToFallback()
                }
            }
            if closing {
                await primary.close()
                throw ConnectionError.closed
            }
            if Task.isCancelled {
                await primary.close()
                throw CancellationError()
            }
            if mode == .primary {
                while mode == .primary {
                    try await waitForPrimaryConnectToSettle()
                    if closing {
                        throw ConnectionError.closed
                    }
                    if Task.isCancelled {
                        throw CancellationError()
                    }
                    if mode == .primary, currentStatus == .connected {
                        return
                    }
                }
            }
        }
        if closing {
            throw ConnectionError.closed
        }
        if Task.isCancelled {
            throw CancellationError()
        }
        try await connectFallback()
        if closing {
            await fallback.close()
            throw ConnectionError.closed
        }
        if Task.isCancelled {
            await fallback.close()
            throw CancellationError()
        }
        try await waitForConnectedStatus()
    }

    private func waitForNextStatus() async -> ConnectionStatus {
        await withCheckedContinuation { continuation in
            statusWaiters[UUID()] = continuation
        }
    }

    private func notifyStatusWaiters(_ status: ConnectionStatus) {
        let waiters = statusWaiters
        statusWaiters = [:]
        for waiter in waiters.values {
            waiter.resume(returning: status)
        }
    }

    private func errorForConnectStatus() -> ConnectionError {
        if let terminalError { return terminalError }
        switch currentStatus {
        case .unauthorized: return .unauthorized
        case .incompatible: return .incompatible
        case .configuration: return .configuration("host configuration error")
        case .closed: return .closed
        default: return .closed
        }
    }

    private func waitForPrimaryConnectToSettle() async throws {
        while true {
            if closing {
                throw ConnectionError.closed
            }
            if Task.isCancelled {
                throw CancellationError()
            }
            if mode != .primary {
                return
            }
            switch currentStatus {
            case .connected:
                return
            case .closed, .unauthorized, .incompatible, .configuration:
                throw errorForConnectStatus()
            case .idle, .connecting, .reconnecting:
                _ = await waitForNextStatus()
            }
        }
    }

    private func waitForConnectedStatus() async throws {
        while true {
            if closing {
                throw ConnectionError.closed
            }
            if Task.isCancelled {
                throw CancellationError()
            }
            switch currentStatus {
            case .connected:
                return
            case .closed, .unauthorized, .incompatible, .configuration:
                throw errorForConnectStatus()
            case .idle, .connecting, .reconnecting:
                _ = await waitForNextStatus()
            }
        }
    }

    private func switchToFallback() async {
        guard mode == .primary, !closing else { return }
        mode = .fallback
        unavailableReason = Self.fallbackVideoReason
        streamingKeys.removeAll()
        standbyEvents.removeAll()
        pendingPrimaryWelcome = nil
        primaryStandbyReady = false
        primaryStandbyReturned = false
        primaryStandbyFailed = false
        invalidatePrimaryPump()
        let oldPrimary = primary
        let seq = lastSeq
        Task {
            await oldPrimary.close()
        }
        await startPump(for: .fallback)
        guard !closing, mode == .fallback else { return }
        setStatus(.reconnecting)
        let (task, id) = ensureFallbackTask(seq: seq)
        Task { [weak self] in
            do {
                try await task.value
                await self?.clearFallbackTask(id: id)
            } catch {
                await self?.recordFallbackFailure(error, id: id)
            }
        }
        startPrimaryRetry()
    }

    private func clearFallbackTask(id: UUID) {
        if fallbackTaskID == id {
            fallbackTask = nil
            fallbackTaskID = nil
        }
    }

    private func ensureFallbackTask(seq: Int) -> (Task<Void, Error>, UUID) {
        if let fallbackTask, let fallbackTaskID {
            return (fallbackTask, fallbackTaskID)
        }
        let fallbackConnection = fallback
        let task = Task {
            await fallbackConnection.setLastSeq(seq)
            try await fallbackConnection.connect()
        }
        let id = UUID()
        fallbackTask = task
        fallbackTaskID = id
        return (task, id)
    }

    private func connectFallback() async throws {
        if closing {
            throw ConnectionError.closed
        }
        if Task.isCancelled {
            throw CancellationError()
        }
        let (task, id) = ensureFallbackTask(seq: lastSeq)
        do {
            try await task.value
            clearFallbackTask(id: id)
        } catch {
            clearFallbackTask(id: id)
            // The primary came back while the fallback was still connecting.
            if !closing, mode == .primary, currentStatus == .connected { return }
            recordFallbackFailure(error, id: id)
            throw error
        }
        if closing {
            await fallback.close()
            throw ConnectionError.closed
        }
    }

    private func recordFallbackFailure(_ error: Error, id: UUID) {
        clearFallbackTask(id: id)
        if error is CancellationError || mode == .primary {
            return
        }
        let mapped = ConnectionError.mapped(from: error)
        terminalError = mapped
        setStatus(Self.status(for: mapped))
    }

    private func startPrimaryRetry() {
        retryTask?.cancel()
        retryTask = nil
        retryGeneration += 1
        signalStandbyWait()
        let generation = retryGeneration
        retryTask = Task { [weak self] in
            await self?.retryPrimaryLoop(generation: generation)
        }
    }

    private func retryPrimaryLoop(generation: Int) async {
        var attempt = 0
        while !Task.isCancelled {
            guard !closing, mode == .fallback, retryGeneration == generation else { return }
            let delay = retryDelay(attempt: attempt)
            if delay > 0 {
                do {
                    try await Task.sleep(nanoseconds: delay * 1_000_000)
                } catch {
                    return
                }
            }
            guard !Task.isCancelled, !closing, mode == .fallback,
                  retryGeneration == generation else {
                return
            }
            attempt += 1
            if await attemptPrimaryRetry(generation: generation) {
                return
            }
        }
    }

    private func retryDelay(attempt: Int) -> UInt64 {
        let shift = UInt64(min(max(0, attempt), 10))
        return min(retryMaxMillis, retryBaseMillis << shift)
    }

    private func attemptPrimaryRetry(generation: Int) async -> Bool {
        guard mode == .fallback, !closing, !Task.isCancelled,
              retryGeneration == generation else { return false }
        await primary.close()
        guard mode == .fallback, !closing, !Task.isCancelled,
              retryGeneration == generation else { return false }
        await primary.setLastSeq(lastSeq)
        guard mode == .fallback, !closing, !Task.isCancelled,
              retryGeneration == generation else { return false }
        primaryStandbyReturned = false
        primaryStandbyReady = false
        primaryStandbyFailed = false
        pendingPrimaryWelcome = nil
        standbyEvents.removeAll()
        await startPump(for: .primary)
        guard mode == .fallback, !closing, !Task.isCancelled,
              retryGeneration == generation else {
            invalidatePrimaryPump()
            return false
        }
        do {
            try await primary.connect()
        } catch {
            invalidatePrimaryPump()
            if closing {
                await primary.close()
            }
            return false
        }
        guard mode == .fallback, !closing, !Task.isCancelled,
              retryGeneration == generation else {
            if closing {
                await primary.close()
            }
            return false
        }
        primaryStandbyReturned = true
        signalStandbyWait()
        while !Task.isCancelled, mode == .fallback, !closing,
              retryGeneration == generation, !primaryStandbyFailed {
            if primaryStandbyReady, pendingPrimaryWelcome != nil,
               inFlightOperations == 0, streamingKeys.isEmpty, !switching {
                if await promoteToPrimary(generation: generation) {
                    return true
                }
                return false
            }
            if Task.isCancelled { return false }
            await withTaskCancellationHandler {
                await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                    if Task.isCancelled {
                        continuation.resume()
                    } else {
                        standbyWaiter = continuation
                    }
                }
            } onCancel: {
                Task { await self.signalStandbyWait() }
            }
        }
        return mode == .primary
    }

    private func promoteToPrimary(generation: Int) async -> Bool {
        guard mode == .fallback, !closing, retryGeneration == generation,
              !switching, inFlightOperations == 0, streamingKeys.isEmpty,
              let welcome = pendingPrimaryWelcome else {
            return false
        }
        switching = true
        mode = .primary
        primaryTicksAfterSeq = lastSeq
        let bufferedEvents = standbyEvents
        standbyEvents.removeAll()
        pendingPrimaryWelcome = nil
        primaryStandbyReady = false
        primaryStandbyReturned = false
        primaryStandbyFailed = false
        unavailableReason = nil
        retryGeneration += 1
        retryTask = nil
        setStatus(.connected)
        emit(.frame(welcome))
        emitStandbyEvents(bufferedEvents)
        await primary.setLastSeq(lastSeq)
        fallbackTask?.cancel()
        fallbackTask = nil
        fallbackTaskID = nil
        invalidateFallbackPump()
        let oldFallback = fallback
        await oldFallback.close()
        switching = false
        let waiters = switchWaiters
        switchWaiters = []
        for waiter in waiters {
            waiter.resume()
        }
        return true
    }

    private func emitStandbyEvents(_ buffered: [(seq: Int, frame: ProtocolFrame)]) {
        for item in buffered.sorted(by: { $0.seq < $1.seq }) {
            guard item.seq > lastSeq else { continue }
            lastSeq = item.seq
            noteStreaming(item.frame)
            emit(.frame(item.frame))
        }
    }

    private func handleStandbyPrimary(_ update: ConnectionUpdate) {
        switch update {
        case .status(let next):
            switch next {
            case .connected:
                break
            case .reconnecting, .closed, .configuration, .unauthorized, .incompatible:
                if primaryStandbyReturned || primaryStandbyReady, !switching {
                    abandonStandbyAttempt()
                }
            case .idle, .connecting:
                break
            }
        case .frame(let frame):
            notePrimarySeq(frame)
            switch frame {
            case .welcome:
                pendingPrimaryWelcome = frame
                primaryStandbyReady = true
                signalStandbyWait()
            case .evt(let event):
                guard !primaryStandbyFailed, event.s > lastSeq else { return }
                if standbyEvents.count >= standbyEventLimit {
                    abandonStandbyAttempt()
                    return
                }
                standbyEvents.append((event.s, frame))
            default:
                break
            }
        }
    }

    private func notePrimarySeq(_ frame: ProtocolFrame) {
        switch frame {
        case .welcome(let welcome):
            // A new connection sends every later event, so nothing before this is still to come.
            primarySeq = welcome.host_seq
        case .evt(let event):
            primarySeq = max(primarySeq, event.s)
        default:
            break
        }
    }

    private func abandonStandbyAttempt() {
        primaryStandbyFailed = true
        primaryStandbyReady = false
        pendingPrimaryWelcome = nil
        standbyEvents.removeAll()
        signalStandbyWait()
    }

    private func signalStandbyWait() {
        guard let waiter = standbyWaiter else { return }
        standbyWaiter = nil
        waiter.resume()
    }

    private func noteStreaming(_ frame: ProtocolFrame) {
        switch frame {
        case .evt(let event):
            switch event.k {
            case "turn.started":
                streamingKeys.insert(Self.streamKey(event.d))
            case "turn.finished":
                streamingKeys.remove(Self.streamKey(event.d))
            default:
                break
            }
        case .tick(let tick):
            switch tick.k {
            case "turn.delta":
                streamingKeys.insert(Self.streamKey(tick.d))
            case "turn.finished":
                streamingKeys.remove(Self.streamKey(tick.d))
            default:
                break
            }
        case .streamOpen(let stream):
            streamingKeys.insert("stream:\(stream.stream_id)")
        case .streamClose(let stream):
            streamingKeys.remove("stream:\(stream.stream_id)")
        default:
            break
        }
        signalStandbyWait()
    }

    private static func streamKey(_ data: JSONObject) -> String {
        if let agentID = data["agent_id"]?.stringValue { return "agent:\(agentID)" }
        if let turnID = data["turn_id"]?.stringValue { return "turn:\(turnID)" }
        return "stream"
    }

    private func handleActive(_ update: ConnectionUpdate, side: Side) async {
        switch update {
        case .status(let next):
            if side == .primary {
                switch next {
                case .reconnecting, .closed, .configuration:
                    await switchToFallback()
                    return
                default:
                    break
                }
            } else if next != .connected {
                // A dropped connection never reports the end of the replies it was carrying.
                streamingKeys.removeAll()
                signalStandbyWait()
            }
            setStatus(next)
        case .frame(let frame):
            if side == .primary {
                notePrimarySeq(frame)
                if case .tick = frame, primarySeq < primaryTicksAfterSeq { return }
            }
            if case .evt(let event) = frame, event.s > lastSeq {
                lastSeq = event.s
            }
            noteStreaming(frame)
            emit(.frame(frame))
        }
    }

    private func startPump(for side: Side) async {
        switch side {
        case .primary:
            primaryPumpGeneration += 1
            let generation = primaryPumpGeneration
            primaryPumpTask?.cancel()
            primaryPumpTask = nil
            let connection = primary
            let updates = await connection.updates()
            guard generation == primaryPumpGeneration, !closing else { return }
            primaryPumpTask = Task { [weak self] in
                var first = true
                for await update in updates {
                    if Task.isCancelled { return }
                    // A fresh stream replays the previous connection's close before connect.
                    if first {
                        first = false
                        if case .status(.closed) = update { continue }
                    }
                    await self?.handle(update, side: .primary, generation: generation)
                }
            }
        case .fallback:
            fallbackPumpGeneration += 1
            let generation = fallbackPumpGeneration
            fallbackPumpTask?.cancel()
            fallbackPumpTask = nil
            let connection = fallback
            let updates = await connection.updates()
            guard generation == fallbackPumpGeneration, !closing else { return }
            fallbackPumpTask = Task { [weak self] in
                var first = true
                for await update in updates {
                    if Task.isCancelled { return }
                    if first {
                        first = false
                        if case .status(.closed) = update { continue }
                    }
                    await self?.handle(update, side: .fallback, generation: generation)
                }
            }
        }
    }

    private func invalidatePrimaryPump() {
        primaryPumpGeneration += 1
        primaryPumpTask?.cancel()
        primaryPumpTask = nil
    }

    private func invalidateFallbackPump() {
        fallbackPumpGeneration += 1
        fallbackPumpTask?.cancel()
        fallbackPumpTask = nil
    }

    private func handle(_ update: ConnectionUpdate, side: Side, generation: Int) async {
        guard !closing else { return }
        switch side {
        case .primary:
            guard generation == primaryPumpGeneration else { return }
            if mode == .primary {
                await handleActive(update, side: .primary)
            } else {
                handleStandbyPrimary(update)
            }
        case .fallback:
            guard generation == fallbackPumpGeneration else { return }
            if mode == .fallback {
                await handleActive(update, side: .fallback)
            }
        }
    }

    private var active: any Connection {
        mode == .fallback ? fallback : primary
    }

    private func awaitNotSwitching() async {
        while switching {
            await withCheckedContinuation { continuation in
                switchWaiters.append(continuation)
            }
        }
    }

    public func close() async {
        closing = true
        notifyStatusWaiters(.closed)
        retryGeneration += 1
        retryTask?.cancel()
        retryTask = nil
        invalidatePrimaryPump()
        invalidateFallbackPump()
        connectTask?.cancel()
        connectTask = nil
        connectTaskID = nil
        fallbackTask?.cancel()
        fallbackTask = nil
        fallbackTaskID = nil
        switching = false
        let waiters = switchWaiters
        switchWaiters = []
        for waiter in waiters {
            waiter.resume()
        }
        standbyEvents.removeAll()
        abandonStandbyAttempt()
        let oldPrimary = primary
        let oldFallback = fallback
        await oldPrimary.close()
        await oldFallback.close()
        terminalError = nil
        unavailableReason = nil
        setStatus(.closed)
    }

    private func finishOperation() {
        inFlightOperations = max(0, inFlightOperations - 1)
        if inFlightOperations == 0 {
            signalStandbyWait()
        }
    }

    public func send(_ frame: ProtocolFrame) async throws {
        await awaitNotSwitching()
        inFlightOperations += 1
        let connection = active
        do {
            try await connection.send(frame)
            finishOperation()
        } catch {
            finishOperation()
            throw error
        }
    }

    public func request(
        method: String,
        params: JSONObject,
        opId: String?
    ) async throws -> JSONObject {
        await awaitNotSwitching()
        inFlightOperations += 1
        let connection = active
        do {
            let result = try await connection.request(method: method, params: params, opId: opId)
            finishOperation()
            return result
        } catch {
            finishOperation()
            throw error
        }
    }

    public func setLastSeq(_ seq: Int) async {
        lastSeq = seq
        await awaitNotSwitching()
        await active.setLastSeq(seq)
    }

    public func resetLastSeq(to seq: Int) async {
        lastSeq = max(0, seq)
        primaryTicksAfterSeq = min(primaryTicksAfterSeq, lastSeq)
        await awaitNotSwitching()
        await active.resetLastSeq(to: lastSeq)
    }

    private func emit(_ update: ConnectionUpdate) {
        for continuation in observers.values {
            continuation.yield(update)
        }
    }

    private func setStatus(_ next: ConnectionStatus) {
        if currentStatus != next {
            currentStatus = next
            emit(.status(next))
        }
        notifyStatusWaiters(next)
    }

    private static func status(for error: ConnectionError) -> ConnectionStatus {
        switch error {
        case .unauthorized:
            return .unauthorized
        case .incompatible:
            return .incompatible
        case .configuration:
            return .configuration
        default:
            return .closed
        }
    }
}
