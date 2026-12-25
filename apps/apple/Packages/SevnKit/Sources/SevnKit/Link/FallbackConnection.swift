import Foundation
import SevnContracts

/// A sevn-link connection that keeps the Mac app connected through the WebSocket session when
/// the local link sidecar is missing, fails to start, or drops while connected.
///
/// The primary `LinkConnection` stays preferred while it is healthy. Its first failure or drop
/// switches the session to the WebSocket fallback for the rest of this connection's lifetime so
/// chat and RPC traffic keep working.
public actor FallbackConnection: Connection {
    private enum Mode {
        case primary
        case fallback
    }

    private let primary: any Connection
    private let fallback: any Connection

    private var mode: Mode = .primary
    private var currentStatus: ConnectionStatus = .idle
    private var terminalError: ConnectionError?
    private var observers: [UUID: AsyncStream<ConnectionUpdate>.Continuation] = [:]
    private var pumpGeneration = 0
    private var pumpTask: Task<Void, Never>?
    private var connectTask: Task<Void, Error>?
    private var connectTaskID: UUID?
    private var fallbackTask: Task<Void, Error>?
    private var fallbackTaskID: UUID?
    private var lastSeq = 0
    private var closing = false

    /// Test and embedding seam: drive any two `Connection`s with the same fallback policy.
    public init(primary: any Connection, fallback: any Connection) {
        self.primary = primary
        self.fallback = fallback
    }

    /// The Mac app's production transport: `LinkConnection`, falling back to WebSocket.
    public init(
        profile: HostProfile,
        clientName: String = "apple-sevnkit",
        caps: [String] = ["files"],
        video: LinkVideo? = nil,
        linkHandshakeTimeout: Duration = .seconds(2),
        requestTimeout: Duration = .seconds(30)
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
    }

    public func status() async -> ConnectionStatus {
        currentStatus
    }

    public func lastTerminalError() async -> ConnectionError? {
        terminalError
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

    private func performConnect() async throws {
        if closing {
            throw ConnectionError.closed
        }
        if mode == .primary {
            await startPump(for: primary)
            do {
                try await primary.connect()
            } catch {
                if Task.isCancelled {
                    throw CancellationError()
                }
                if mode == .primary {
                    await switchToFallback()
                }
            }
            if mode == .primary {
                return
            }
        }
        try await connectFallback()
    }

    private func switchToFallback() async {
        guard mode == .primary, !closing else { return }
        mode = .fallback
        let oldPrimary = primary
        let fallbackConnection = fallback
        let seq = lastSeq
        Task {
            await oldPrimary.close()
        }
        if seq != 0 {
            Task {
                await fallbackConnection.setLastSeq(seq)
            }
        }
        await startPump(for: fallback)
        setStatus(.reconnecting)
        let (task, id) = ensureFallbackTask()
        Task { [weak self] in
            do {
                try await task.value
            } catch {
                await self?.recordFallbackFailure(error, id: id)
            }
        }
    }

    private func ensureFallbackTask() -> (Task<Void, Error>, UUID) {
        if let fallbackTask, let fallbackTaskID {
            return (fallbackTask, fallbackTaskID)
        }
        let fallbackConnection = fallback
        let task = Task {
            try await fallbackConnection.connect()
        }
        let id = UUID()
        fallbackTask = task
        fallbackTaskID = id
        return (task, id)
    }

    private func connectFallback() async throws {
        let (task, id) = ensureFallbackTask()
        do {
            try await task.value
            if fallbackTaskID == id {
                fallbackTask = nil
                fallbackTaskID = nil
            }
        } catch {
            if fallbackTaskID == id {
                fallbackTask = nil
                fallbackTaskID = nil
            }
            recordFallbackFailure(error, id: id)
            throw error
        }
    }

    private func recordFallbackFailure(_ error: Error, id: UUID) {
        if fallbackTaskID == id {
            fallbackTask = nil
            fallbackTaskID = nil
        }
        if error is CancellationError {
            return
        }
        let mapped = ConnectionError.mapped(from: error)
        terminalError = mapped
        setStatus(Self.status(for: mapped))
    }

    private func startPump(for connection: any Connection) async {
        pumpGeneration += 1
        let generation = pumpGeneration
        pumpTask?.cancel()
        pumpTask = nil
        let updates = await connection.updates()
        guard generation == pumpGeneration, !closing else { return }
        pumpTask = Task { [weak self] in
            for await update in updates {
                if Task.isCancelled { return }
                await self?.handle(update: update, generation: generation)
            }
        }
    }

    private func handle(update: ConnectionUpdate, generation: Int) async {
        guard generation == pumpGeneration, !closing else { return }
        if mode == .primary, case .status(let next) = update {
            switch next {
            case .reconnecting, .closed, .configuration:
                await switchToFallback()
                return
            default:
                break
            }
        }
        switch update {
        case .status(let next):
            setStatus(next)
        case .frame(let frame):
            emit(.frame(frame))
        }
    }

    private var active: any Connection {
        mode == .fallback ? fallback : primary
    }

    public func close() async {
        closing = true
        pumpGeneration += 1
        pumpTask?.cancel()
        pumpTask = nil
        connectTask?.cancel()
        connectTask = nil
        connectTaskID = nil
        fallbackTask?.cancel()
        fallbackTask = nil
        fallbackTaskID = nil
        let oldPrimary = primary
        let oldFallback = fallback
        await oldPrimary.close()
        await oldFallback.close()
        terminalError = nil
        setStatus(.closed)
    }

    public func send(_ frame: ProtocolFrame) async throws {
        try await active.send(frame)
    }

    public func request(
        method: String,
        params: JSONObject,
        opId: String?
    ) async throws -> JSONObject {
        try await active.request(method: method, params: params, opId: opId)
    }

    public func setLastSeq(_ seq: Int) async {
        lastSeq = seq
        await active.setLastSeq(seq)
    }

    public func resetLastSeq(to seq: Int) async {
        lastSeq = max(0, seq)
        await active.resetLastSeq(to: lastSeq)
    }

    private func emit(_ update: ConnectionUpdate) {
        for continuation in observers.values {
            continuation.yield(update)
        }
    }

    private func setStatus(_ next: ConnectionStatus) {
        if currentStatus == next { return }
        currentStatus = next
        emit(.status(next))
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
