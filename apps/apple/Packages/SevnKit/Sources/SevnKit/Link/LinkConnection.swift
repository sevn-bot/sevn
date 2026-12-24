import Foundation
import SevnContracts
import SevnLink

private enum LinkEvent: @unchecked Sendable {
    case open(Channel)
    case text(Channel, String)
    case binary(Channel, Data)
    case close(code: Int, reason: String)
    case state(LinkState)
    case failure(ConnectionError)
}

private final class LinkListenerBridge: LinkListener, @unchecked Sendable {
    let continuation: AsyncStream<LinkEvent>.Continuation

    init(_ continuation: AsyncStream<LinkEvent>.Continuation) {
        self.continuation = continuation
    }

    func onOpen(channel: Channel) {
        continuation.yield(.open(channel))
    }

    func onText(channel: Channel, text: String) {
        continuation.yield(.text(channel, text))
    }

    func onBinary(channel: Channel, bytes: Data) {
        continuation.yield(.binary(channel, bytes))
    }

    func onClose(code: UInt16, reason: String) {
        continuation.yield(.close(code: Int(code), reason: reason))
    }

    func onState(state: LinkState) {
        continuation.yield(.state(state))
    }
}

private final class LinkAttempt {
    let token = UUID()
    let client: LinkClient
    let listenerBridge: LinkListenerBridge
    let signalingBridge: LinkSignaling
    let signer: UnusedHandshakeSigner
    let video: LinkVideo?
    let continuation: AsyncStream<LinkEvent>.Continuation
    var pumpTask: Task<Void, Never>?
    var timeoutTask: Task<Void, Never>?
    var endContinuation: CheckedContinuation<ConnectionError, Never>?

    init(
        client: LinkClient,
        listenerBridge: LinkListenerBridge,
        signalingBridge: LinkSignaling,
        signer: UnusedHandshakeSigner,
        video: LinkVideo?,
        continuation: AsyncStream<LinkEvent>.Continuation
    ) {
        self.client = client
        self.listenerBridge = listenerBridge
        self.signalingBridge = signalingBridge
        self.signer = signer
        self.video = video
        self.continuation = continuation
    }
}

private struct PendingRequestMeta {
    let method: String
    let cursor: Int?
}

private struct PendingSyncResponse {
    let continuation: CheckedContinuation<JSONObject, Error>
    let result: JSONObject
    var remaining: Set<Int>
}

/// A sevn-link client peer presented as the shared `Connection` protocol (plan 0068 D7).
///
/// Signaling (`link.offer` / `link.candidate` / `link.close`) travels over an existing
/// authenticated `Connection` (the local WebSocket session; the edge in 0080). All
/// protocol RPC/event traffic travels over the WebRTC DataChannels. FFI callbacks are
/// serialized into an `AsyncStream` so they never block a Rust thread; every state change
/// runs on this actor.
public actor LinkConnection: Connection {
    private let signaling: any Connection
    private let ownsSignaling: Bool
    private let clientName: String
    private let caps: [String]
    private let video: LinkVideo?
    private let handshakeTimeout: Duration
    private let requestTimeout: Duration
    private let reconnectBaseMillis: UInt64
    private let reconnectMaxMillis: UInt64

    private var currentStatus: ConnectionStatus = .idle
    private var observers: [UUID: AsyncStream<ConnectionUpdate>.Continuation] = [:]
    private var pending: [String: CheckedContinuation<JSONObject, Error>] = [:]
    private var pendingMeta: [String: PendingRequestMeta] = [:]
    private var pendingSync: [String: PendingSyncResponse] = [:]
    private var requestTimeoutTasks: [String: Task<Void, Never>] = [:]
    private var handshakeWaiters: [UUID: CheckedContinuation<Void, Error>] = [:]
    private var terminalError: ConnectionError?
    private var runTask: Task<Void, Never>?
    private var runGeneration = 0
    private var currentAttempt: LinkAttempt?
    private var shouldRun = false
    private var everConnected = false
    private var welcomed = false
    private var reconnectAttempt = 0
    private var nextID = 1
    private var lastSeq = 0
    private var deliveredSeqs: Set<Int> = []

    public init(
        signaling: any Connection,
        clientName: String = "apple-sevnkit",
        caps: [String] = ["files"],
        video: LinkVideo? = nil,
        handshakeTimeout: Duration = .seconds(10),
        requestTimeout: Duration = .seconds(30),
        reconnectBaseMillis: UInt64 = 500,
        reconnectMaxMillis: UInt64 = 10_000
    ) {
        self.signaling = signaling
        self.ownsSignaling = false
        self.clientName = clientName
        self.caps = caps.filter { $0 != "agui_events" }
        self.video = video
        self.handshakeTimeout = handshakeTimeout
        self.requestTimeout = requestTimeout
        self.reconnectBaseMillis = reconnectBaseMillis
        self.reconnectMaxMillis = reconnectMaxMillis
    }

    public init(
        profile: HostProfile,
        clientName: String = "apple-sevnkit",
        caps: [String] = ["files"],
        video: LinkVideo? = nil,
        handshakeTimeout: Duration = .seconds(10),
        requestTimeout: Duration = .seconds(30),
        reconnectBaseMillis: UInt64 = 500,
        reconnectMaxMillis: UInt64 = 10_000
    ) {
        self.signaling = WebSocketConnection(profile: profile, caps: caps)
        self.ownsSignaling = true
        self.clientName = clientName
        self.caps = caps.filter { $0 != "agui_events" }
        self.video = video
        self.handshakeTimeout = handshakeTimeout
        self.requestTimeout = requestTimeout
        self.reconnectBaseMillis = reconnectBaseMillis
        self.reconnectMaxMillis = reconnectMaxMillis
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

    public func setLastSeq(_ seq: Int) async {
        lastSeq = seq
    }

    public func resetLastSeq(to seq: Int) async {
        lastSeq = max(0, seq)
    }

    public func connect() async throws {
        if currentStatus == .connected { return }
        if currentStatus == .unauthorized { throw ConnectionError.unauthorized }
        if currentStatus == .incompatible { throw ConnectionError.incompatible }
        if currentStatus == .configuration {
            throw terminalError ?? ConnectionError.configuration("host configuration error")
        }
        shouldRun = true
        if runTask == nil {
            runGeneration += 1
            let generation = runGeneration
            runTask = Task { [weak self] in
                await self?.runLoop(generation: generation)
            }
        }
        let waiterID = UUID()
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                if currentStatus == .connected {
                    continuation.resume()
                } else if Task.isCancelled {
                    continuation.resume(throwing: CancellationError())
                } else {
                    handshakeWaiters[waiterID] = continuation
                }
            }
        } onCancel: {
            Task { await self.cancelHandshakeWaiter(waiterID) }
        }
    }

    private func cancelHandshakeWaiter(_ id: UUID) {
        if let waiter = handshakeWaiters.removeValue(forKey: id) {
            waiter.resume(throwing: CancellationError())
        }
    }

    public func close() async {
        shouldRun = false
        runGeneration += 1
        let activeRun = runTask
        activeRun?.cancel()
        runTask = nil
        if ownsSignaling {
            await signaling.close()
        }
        if let attempt = currentAttempt {
            await attempt.signalingBridge.sendClose()
            terminateAttempt(attempt, error: .closed)
        }
        if let activeRun {
            await activeRun.value
        }
        finishHandshake(.closed)
        failPending(ConnectionError.closed)
        terminalError = nil
        welcomed = false
        everConnected = false
        reconnectAttempt = 0
        deliveredSeqs.removeAll()
        setStatus(.closed)
    }

    public func send(_ frame: ProtocolFrame) async throws {
        guard currentStatus == .connected, let attempt = currentAttempt else {
            throw ConnectionError.notConnected
        }
        let text = try FrameCodec.encode(frame)
        attempt.client.sendText(channel: .rpc, text: text)
    }

    public func request(
        method: String,
        params: JSONObject,
        opId: String?
    ) async throws -> JSONObject {
        guard currentStatus == .connected, let attempt = currentAttempt else {
            throw ConnectionError.notConnected
        }
        var body = params
        let given = opId ?? body["op_id"]?.stringValue
        if ProtocolMethods.isMutating(method) {
            if let given, !given.isEmpty {
                body["op_id"] = .string(given)
            } else {
                body["op_id"] = .string(UUID().uuidString.lowercased())
            }
        } else if let given, !given.isEmpty {
            body["op_id"] = .string(given)
        }
        let id = String(nextID)
        nextID += 1
        let req = Req(id: id, m: method, p: body)
        let text = try FrameCodec.encode(.req(req))
        let timeout = requestTimeout
        let cursor = method == "sync.since" ? params["seq"]?.intValue : nil
        return try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<JSONObject, Error>) in
            pending[id] = continuation
            pendingMeta[id] = PendingRequestMeta(method: method, cursor: cursor)
            requestTimeoutTasks[id] = Task { [weak self] in
                do {
                    try await Task.sleep(for: timeout)
                } catch {
                    return
                }
                guard !Task.isCancelled else { return }
                await self?.timeoutRequest(id)
            }
            attempt.client.sendText(channel: .rpc, text: text)
        }
    }

    private func timeoutRequest(_ id: String) {
        if let gated = pendingSync.removeValue(forKey: id) {
            requestTimeoutTasks.removeValue(forKey: id)?.cancel()
            pendingMeta.removeValue(forKey: id)
            gated.continuation.resume(throwing: ConnectionError.timeout)
            return
        }
        guard let continuation = pending.removeValue(forKey: id) else { return }
        requestTimeoutTasks.removeValue(forKey: id)?.cancel()
        pendingMeta.removeValue(forKey: id)
        continuation.resume(throwing: ConnectionError.timeout)
    }

    private func runLoop(generation: Int) async {
        let initialDeadline: Date? = everConnected
            ? nil
            : Date().addingTimeInterval(Self.seconds(handshakeTimeout))
        while shouldRun && runGeneration == generation {
            if let initialDeadline, !everConnected, Date() >= initialDeadline {
                finishInitialHandshakeTimeout()
                break
            }
            let signalingStatus = await signaling.status()
            if signalingStatus != .connected {
                do {
                    try await signaling.connect()
                } catch {
                    if !shouldRun || runGeneration != generation { break }
                    let mapped = Self.mapConnectionError(error)
                    if mapped.isTerminal {
                        terminalError = mapped
                        setTerminal(mapped)
                        finishHandshake(mapped)
                        shouldRun = false
                        runTask = nil
                        break
                    }
                    if mapped == .timeout, !everConnected {
                        finishInitialHandshakeTimeout()
                        break
                    }
                    if !everConnected, let initialDeadline, Date() >= initialDeadline {
                        finishInitialHandshakeTimeout()
                        break
                    }
                    reconnectAttempt += 1
                    setStatus(.reconnecting)
                    await sleepBackoff()
                    continue
                }
            }
            if !shouldRun || runGeneration != generation { break }
            setStatus(everConnected || reconnectAttempt > 0 ? .reconnecting : .connecting)
            var attemptTimeout = handshakeTimeout
            if let initialDeadline, !everConnected {
                let remaining = initialDeadline.timeIntervalSinceNow
                if remaining <= 0 {
                    finishInitialHandshakeTimeout()
                    break
                }
                attemptTimeout = .milliseconds(max(1, Int(remaining * 1000)))
            }
            let error = await runAttempt(timeout: attemptTimeout)
            if !shouldRun || runGeneration != generation { break }
            if error.isTerminal {
                terminalError = error
                setTerminal(error)
                finishHandshake(error)
                shouldRun = false
                runTask = nil
                break
            }
            if error == .timeout, !everConnected {
                finishInitialHandshakeTimeout()
                break
            }
            if !everConnected, let initialDeadline, Date() >= initialDeadline {
                finishInitialHandshakeTimeout()
                break
            }
            reconnectAttempt += 1
            setStatus(.reconnecting)
            await sleepBackoff()
        }
    }

    private func finishInitialHandshakeTimeout() {
        finishHandshake(.timeout)
        terminalError = .timeout
        setStatus(.closed)
        shouldRun = false
        runTask = nil
    }

    private static func seconds(_ duration: Duration) -> TimeInterval {
        let components = duration.components
        return Double(components.seconds) + Double(components.attoseconds) / 1e18
    }

    private func sleepBackoff() async {
        let attempt = max(1, reconnectAttempt)
        let shift = UInt64(min(attempt - 1, 10))
        let base = min(reconnectMaxMillis, reconnectBaseMillis << shift)
        let delay = attempt == 1 ? reconnectBaseMillis : base
        if delay > 0 {
            try? await Task.sleep(nanoseconds: delay * 1_000_000)
        }
    }

    private func runAttempt(timeout attemptTimeout: Duration) async -> ConnectionError {
        welcomed = false
        let client = LinkClient(config: LinkConfig(clientName: clientName))
        let (stream, continuation) = AsyncStream.makeStream(of: LinkEvent.self)
        let listenerBridge = LinkListenerBridge(continuation)
        client.setListener(listener: listenerBridge)
        if let video {
            client.startVideo(listener: video)
        }
        let signalingBridge = LinkSignaling(
            connection: signaling,
            client: client
        ) { error in
            continuation.yield(.failure(error))
        }
        let signer = UnusedHandshakeSigner()
        do {
            try client.connect(signaling: signalingBridge, signer: signer)
        } catch {
            continuation.finish()
            client.close()
            return Self.mapLinkError(error)
        }
        let attempt = LinkAttempt(
            client: client,
            listenerBridge: listenerBridge,
            signalingBridge: signalingBridge,
            signer: signer,
            video: video,
            continuation: continuation
        )
        currentAttempt = attempt
        let token = attempt.token
        return await withCheckedContinuation { (end: CheckedContinuation<ConnectionError, Never>) in
            attempt.endContinuation = end
            attempt.pumpTask = Task { [weak self] in
                for await event in stream {
                    guard !Task.isCancelled else { break }
                    await self?.handle(event, token: token)
                }
            }
            let timeout = attemptTimeout
            attempt.timeoutTask = Task { [weak self] in
                do {
                    try await Task.sleep(for: timeout)
                } catch {
                    return
                }
                guard !Task.isCancelled else { return }
                await self?.handshakeTimedOut(token: token)
            }
        }
    }

    private func handshakeTimedOut(token: UUID) async {
        guard let attempt = currentAttempt, attempt.token == token, !welcomed else { return }
        terminateAttempt(attempt, error: .timeout)
    }

    private func terminateAttempt(_ attempt: LinkAttempt, error: ConnectionError) {
        guard currentAttempt?.token == attempt.token else { return }
        currentAttempt = nil
        attempt.timeoutTask?.cancel()
        attempt.pumpTask?.cancel()
        attempt.continuation.finish()
        failPending(error)
        attempt.client.close()
        let end = attempt.endContinuation
        attempt.endContinuation = nil
        end?.resume(returning: error)
    }

    private func handle(_ event: LinkEvent, token: UUID) async {
        guard let attempt = currentAttempt, attempt.token == token else { return }
        switch event {
        case .open:
            break
        case .state(.connecting):
            break
        case .state(.connected):
            guard !welcomed else { break }
            welcomed = true
            everConnected = true
            reconnectAttempt = 0
            attempt.timeoutTask?.cancel()
            setStatus(.connected)
            emit(.frame(.welcome(Welcome(caps: caps, host_seq: 0, proto: 1))))
            finishHandshake(nil)
        case .state(.closed):
            terminateAttempt(attempt, error: .transport("connection closed"))
        case .close(let code, let reason):
            let error: ConnectionError
            switch code {
            case 4001, 4003:
                error = .unauthorized
            case 4002:
                error = .incompatible
            default:
                error = .transport(reason.isEmpty ? "connection closed" : reason)
            }
            terminateAttempt(attempt, error: error)
        case .failure(let error):
            terminateAttempt(attempt, error: error)
        case .binary:
            break
        case .text(_, let text):
            do {
                let frame = try FrameCodec.decode(text)
                handle(frame: frame)
            } catch {
                terminateAttempt(
                    attempt,
                    error: .transport("invalid link frame: \(error.localizedDescription)")
                )
            }
        }
    }

    private func handle(frame: ProtocolFrame) {
        switch frame {
        case .res(let res):
            handleResponse(res)
        case .evt(let event):
            deliveredSeqs.insert(event.s)
            pruneDeliveredSeqs(around: event.s)
            emit(.frame(.evt(event)))
            releasePendingSync(for: event.s)
        default:
            emit(.frame(frame))
        }
    }

    private func pruneDeliveredSeqs(around seq: Int) {
        guard deliveredSeqs.count > 4096 else { return }
        let cutoff = seq - 2048
        deliveredSeqs = deliveredSeqs.filter { $0 >= cutoff }
    }

    private func handleResponse(_ res: Res) {
        guard let continuation = pending.removeValue(forKey: res.id) else { return }
        let meta = pendingMeta[res.id]
        if let result = res.r {
            if meta?.method == "sync.since",
               let cursor = meta?.cursor,
               let next = result["next_seq"]?.intValue,
               next > cursor {
                var remaining = Set((cursor + 1)...next)
                remaining.subtract(deliveredSeqs)
                if !remaining.isEmpty {
                    pendingSync[res.id] = PendingSyncResponse(
                        continuation: continuation,
                        result: result,
                        remaining: remaining
                    )
                    return
                }
            }
            requestTimeoutTasks.removeValue(forKey: res.id)?.cancel()
            pendingMeta.removeValue(forKey: res.id)
            continuation.resume(returning: result)
        } else if let error = res.e {
            requestTimeoutTasks.removeValue(forKey: res.id)?.cancel()
            pendingMeta.removeValue(forKey: res.id)
            continuation.resume(
                throwing: ProtocolRPCError(
                    code: error.code,
                    message: error.message,
                    data: error.data
                )
            )
        } else {
            requestTimeoutTasks.removeValue(forKey: res.id)?.cancel()
            pendingMeta.removeValue(forKey: res.id)
            continuation.resume(
                throwing: ConnectionError.transport("response without result or error")
            )
        }
    }

    private func releasePendingSync(for seq: Int) {
        for id in Array(pendingSync.keys) {
            guard var response = pendingSync[id] else { continue }
            guard response.remaining.remove(seq) != nil else { continue }
            if response.remaining.isEmpty {
                pendingSync.removeValue(forKey: id)
                requestTimeoutTasks.removeValue(forKey: id)?.cancel()
                pendingMeta.removeValue(forKey: id)
                response.continuation.resume(returning: response.result)
            } else {
                pendingSync[id] = response
            }
        }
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

    private func setTerminal(_ error: ConnectionError) {
        terminalError = error
        switch error {
        case .unauthorized:
            setStatus(.unauthorized)
        case .incompatible:
            setStatus(.incompatible)
        case .configuration:
            setStatus(.configuration)
        default:
            setStatus(.closed)
        }
    }

    private func finishHandshake(_ error: ConnectionError?) {
        let waiters = handshakeWaiters
        handshakeWaiters = [:]
        for waiter in waiters.values {
            if let error {
                waiter.resume(throwing: error)
            } else {
                waiter.resume()
            }
        }
    }

    private func failPending(_ error: Error) {
        let waiting = pending
        pending = [:]
        let gated = pendingSync
        pendingSync = [:]
        let timers = requestTimeoutTasks
        requestTimeoutTasks = [:]
        pendingMeta = [:]
        for timer in timers.values {
            timer.cancel()
        }
        for continuation in waiting.values {
            continuation.resume(throwing: error)
        }
        for response in gated.values {
            response.continuation.resume(throwing: error)
        }
    }

    private static func mapLinkError(_ error: Error) -> ConnectionError {
        let message = error.localizedDescription
        if message.contains("invalid config") {
            return .configuration(message)
        }
        return .transport(message)
    }

    private static func mapConnectionError(_ error: Error) -> ConnectionError {
        if let connectionError = error as? ConnectionError {
            return connectionError
        }
        if let closed = error as? TransportClosed {
            if closed.code == 4002 { return .incompatible }
            if closed.code == 4001 || closed.code == 4003 { return .unauthorized }
            if closed.reason == "connection timed out" { return .timeout }
            return .transport(closed.reason.isEmpty ? "connection closed" : closed.reason)
        }
        if let rpc = error as? ProtocolRPCError {
            return .transport(rpc.message)
        }
        return .transport(error.localizedDescription)
    }
}

private extension ConnectionError {
    var isTerminal: Bool {
        switch self {
        case .unauthorized, .incompatible, .configuration:
            return true
        case .notConnected, .closed, .timeout, .transport:
            return false
        }
    }
}
