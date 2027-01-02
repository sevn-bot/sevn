import Foundation
import SevnContracts
import SevnLink

private enum LinkEvent: @unchecked Sendable {
    case open(Channel)
    case text(Channel, String)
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
        // The SevnKit Connection protocol carries text frames; binary streams are not
        // part of it yet. Ignore here instead of forwarding a dead event branch.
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
    let signer: any HandshakeSigner
    let video: LinkVideo?
    let continuation: AsyncStream<LinkEvent>.Continuation
    var pumpTask: Task<Void, Never>?
    var timeoutTask: Task<Void, Never>?
    var endContinuation: CheckedContinuation<ConnectionError, Never>?

    init(
        client: LinkClient,
        listenerBridge: LinkListenerBridge,
        signalingBridge: LinkSignaling,
        signer: any HandshakeSigner,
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

private struct PendingRequest {
    let continuation: CheckedContinuation<JSONObject, Error>
    let method: String
    let cursor: Int?
    var gatedResult: JSONObject?
    var remaining: Set<Int> = []
    var timeoutTask: Task<Void, Never>?
}

/// One-shot race box for bounding `signaling.connect()` without letting a
/// non-cancellation-aware peer keep the link handshake suspended forever.
private final class ConnectRace: @unchecked Sendable {
    private let lock = NSLock()
    private var continuation: CheckedContinuation<Void, Error>?
    private var result: Result<Void, Error>?
    private var tasks: [Task<Void, Never>] = []

    func install(_ continuation: CheckedContinuation<Void, Error>) {
        lock.lock()
        if let result {
            lock.unlock()
            continuation.resume(with: result)
            return
        }
        self.continuation = continuation
        lock.unlock()
    }

    func setTasks(_ tasks: [Task<Void, Never>]) {
        lock.lock()
        if result != nil {
            lock.unlock()
            for task in tasks { task.cancel() }
            return
        }
        self.tasks = tasks
        lock.unlock()
    }

    func finish(_ result: Result<Void, Error>) {
        lock.lock()
        if self.result != nil {
            lock.unlock()
            return
        }
        self.result = result
        let continuation = self.continuation
        self.continuation = nil
        let tasks = self.tasks
        self.tasks = []
        lock.unlock()
        for task in tasks { task.cancel() }
        continuation?.resume(with: result)
    }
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
    let ownsSignaling: Bool
    private let clientName: String
    private let caps: [String]
    private let video: LinkVideo?
    private let handshakeSigner: (any HandshakeSigner)?
    private let handshakeTimeout: Duration
    private let requestTimeout: Duration
    private let reconnectBaseMillis: UInt64
    private let reconnectMaxMillis: UInt64

    private var currentStatus: ConnectionStatus = .idle
    private var observers: [UUID: AsyncStream<ConnectionUpdate>.Continuation] = [:]
    private var pending: [String: PendingRequest] = [:]
    private var handshakeWaiters: [UUID: CheckedContinuation<Void, Error>] = [:]
    private var terminalError: ConnectionError?
    private var runTask: Task<Void, Never>?
    private var runGeneration = 0
    private var currentAttempt: LinkAttempt?
    private var shouldRun = false
    private var everConnected = false
    private var welcomed = false
    private var probeInFlight = false
    private var reconnectAttempt = 0
    private var nextID = 1
    private var lastSeq = 0
    private var deliveredSeqs: Set<Int> = []

    public init(
        signaling: any Connection,
        ownsSignaling: Bool = false,
        clientName: String = "apple-sevnkit",
        caps: [String] = ["files"],
        video: LinkVideo? = nil,
        signer: (any HandshakeSigner)? = nil,
        handshakeTimeout: Duration = .seconds(10),
        requestTimeout: Duration = .seconds(30),
        reconnectBaseMillis: UInt64 = 500,
        reconnectMaxMillis: UInt64 = 10_000
    ) {
        self.signaling = signaling
        self.ownsSignaling = ownsSignaling
        self.clientName = clientName
        self.caps = Self.sanitizedCaps(caps)
        self.video = video
        self.handshakeSigner = signer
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
        signer: (any HandshakeSigner)? = nil,
        handshakeTimeout: Duration = .seconds(10),
        requestTimeout: Duration = .seconds(30),
        reconnectBaseMillis: UInt64 = 500,
        reconnectMaxMillis: UInt64 = 10_000
    ) {
        let sanitized = Self.sanitizedCaps(caps)
        self.signaling = WebSocketConnection(profile: profile, caps: sanitized)
        self.ownsSignaling = true
        self.clientName = clientName
        self.caps = sanitized
        self.video = video
        self.handshakeSigner = signer
        self.handshakeTimeout = handshakeTimeout
        self.requestTimeout = requestTimeout
        self.reconnectBaseMillis = reconnectBaseMillis
        self.reconnectMaxMillis = reconnectMaxMillis
    }

    private static func sanitizedCaps(_ caps: [String]) -> [String] {
        caps.filter { $0 != "agui_events" }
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
        probeInFlight = false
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
        return try await sendRequest(
            method: method,
            params: params,
            opId: opId,
            attempt: attempt
        )
    }

    private func sendRequest(
        method: String,
        params: JSONObject,
        opId: String?,
        attempt: LinkAttempt
    ) async throws -> JSONObject {
        let body = normalizeRequestParams(method: method, params: params, opId: opId)
        let id = String(nextID)
        nextID += 1
        let req = Req(id: id, m: method, p: body)
        let text = try FrameCodec.encode(.req(req))
        let timeout = requestTimeout
        let cursor = method == "sync.since" ? params["seq"]?.intValue : nil
        return try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<JSONObject, Error>) in
            var entry = PendingRequest(
                continuation: continuation,
                method: method,
                cursor: cursor
            )
            entry.timeoutTask = Task { [weak self] in
                do {
                    try await Task.sleep(for: timeout)
                } catch {
                    return
                }
                guard !Task.isCancelled else { return }
                await self?.timeoutRequest(id)
            }
            pending[id] = entry
            attempt.client.sendText(channel: .rpc, text: text)
        }
    }

    private func timeoutRequest(_ id: String) {
        guard let request = pending.removeValue(forKey: id) else { return }
        request.timeoutTask?.cancel()
        request.continuation.resume(throwing: ConnectionError.timeout)
    }

    private func runLoop(generation: Int) async {
        let initialDeadline: Date? = everConnected
            ? nil
            : Date().addingTimeInterval(Self.seconds(handshakeTimeout))
        while shouldRun && runGeneration == generation {
            let attemptDeadline = (initialDeadline != nil && !everConnected)
                ? initialDeadline!
                : Date().addingTimeInterval(Self.seconds(handshakeTimeout))
            guard let signalingBudget = Self.remaining(until: attemptDeadline) else {
                if !everConnected {
                    finishInitialHandshakeTimeout(generation: generation)
                    break
                }
                if await retryBackoff(generation: generation) { break }
                continue
            }
            if await signaling.status() != .connected {
                do {
                    try await connectSignaling(within: signalingBudget)
                } catch {
                    if !shouldRun || runGeneration != generation { break }
                    let mapped = ConnectionError.mapped(from: error)
                    if mapped.isTerminal {
                        finishTerminal(mapped, generation: generation)
                        break
                    }
                    if mapped == .timeout, !everConnected {
                        finishInitialHandshakeTimeout(generation: generation)
                        break
                    }
                    if !everConnected, Date() >= attemptDeadline {
                        finishInitialHandshakeTimeout(generation: generation)
                        break
                    }
                    if await retryBackoff(generation: generation) { break }
                    continue
                }
            }
            if !shouldRun || runGeneration != generation { break }
            guard let attemptBudget = Self.remaining(until: attemptDeadline) else {
                if !everConnected {
                    finishInitialHandshakeTimeout(generation: generation)
                    break
                }
                if await retryBackoff(generation: generation) { break }
                continue
            }
            setStatus(everConnected || reconnectAttempt > 0 ? .reconnecting : .connecting)
            let error = await runAttempt(timeout: attemptBudget)
            if !shouldRun || runGeneration != generation { break }
            if error.isTerminal {
                finishTerminal(error, generation: generation)
                break
            }
            if error == .timeout, !everConnected {
                finishInitialHandshakeTimeout(generation: generation)
                break
            }
            if !everConnected, Date() >= attemptDeadline {
                finishInitialHandshakeTimeout(generation: generation)
                break
            }
            if await retryBackoff(generation: generation) { break }
        }
    }

    private func finishTerminal(_ error: ConnectionError, generation: Int) {
        terminalError = error
        setTerminal(error)
        finishHandshake(error)
        shouldRun = false
        if runGeneration == generation {
            runTask = nil
        }
    }

    private func finishInitialHandshakeTimeout(generation: Int) {
        finishHandshake(.timeout)
        terminalError = .timeout
        setStatus(.closed)
        shouldRun = false
        if runGeneration == generation {
            runTask = nil
        }
    }

    private func retryBackoff(generation: Int) async -> Bool {
        reconnectAttempt += 1
        setStatus(.reconnecting)
        await sleepBackoff()
        return !shouldRun || runGeneration != generation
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

    private func connectSignaling(within timeout: Duration) async throws {
        if await signaling.status() == .connected { return }
        let race = ConnectRace()
        let signaling = self.signaling
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                race.install(continuation)
                let connectTask = Task {
                    do {
                        try await signaling.connect()
                        race.finish(.success(()))
                    } catch {
                        race.finish(.failure(error))
                    }
                }
                let timeoutTask = Task {
                    do {
                        try await Task.sleep(for: timeout)
                    } catch {
                        return
                    }
                    race.finish(.failure(ConnectionError.timeout))
                }
                race.setTasks([connectTask, timeoutTask])
            }
        } onCancel: {
            race.finish(.failure(CancellationError()))
        }
    }

    static func relayCredentials(
        from signaling: any Connection
    ) async throws -> EdgeRelayCredentials? {
        guard let source = signaling as? any RelayCredentialsDelivering else {
            return nil
        }
        return try await source.relayCredentials()
    }

    private func runAttempt(timeout attemptTimeout: Duration) async -> ConnectionError {
        welcomed = false
        probeInFlight = false
        let relayCredentials: EdgeRelayCredentials?
        do {
            relayCredentials = try await Self.relayCredentials(from: signaling)
        } catch let error as ConnectionError {
            return error
        } catch {
            return ConnectionError.mapped(from: error)
        }
        let relay = relayCredentials.map { credentials in
            LinkRelayCredentials(
                hostId: credentials.hostID,
                deviceId: credentials.deviceID,
                urls: credentials.urls,
                username: credentials.username,
                credential: credentials.credential,
                ttl: credentials.ttl
            )
        }
        let client = LinkClient(
            config: LinkConfig(clientName: clientName, relay: relay)
        )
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
        let signer: any HandshakeSigner = handshakeSigner ?? UnusedHandshakeSigner()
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
            attempt.timeoutTask = Task { [weak self] in
                do {
                    try await Task.sleep(for: attemptTimeout)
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
        probeInFlight = false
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
            guard !welcomed, !probeInFlight else { break }
            probeInFlight = true
            Task { [weak self] in
                await self?.probeWelcome(token: token)
            }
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

    private func probeWelcome(token: UUID) async {
        guard let attempt = currentAttempt, attempt.token == token, probeInFlight else { return }
        let result: JSONObject
        do {
            result = try await sendRequest(
                method: "sync.since",
                params: ["seq": .int(Int.max), "limit": .int(1)],
                opId: nil,
                attempt: attempt
            )
        } catch {
            guard let current = currentAttempt, current.token == token, probeInFlight, !welcomed else {
                return
            }
            let mapped = ConnectionError.mapped(from: error)
            terminateAttempt(current, error: mapped)
            finishHandshake(mapped)
            return
        }
        let hostSeq = result["host_seq"]?.intValue ?? 0
        guard let current = currentAttempt, current.token == token, probeInFlight, !welcomed else {
            return
        }
        probeInFlight = false
        welcomed = true
        everConnected = true
        reconnectAttempt = 0
        current.timeoutTask?.cancel()
        setStatus(.connected)
        emit(.frame(.welcome(Welcome(caps: caps, host_seq: hostSeq, proto: 1))))
        finishHandshake(nil)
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
        guard var request = pending[res.id] else { return }
        if let result = res.r {
            if request.method == "sync.since",
               let cursor = request.cursor,
               let next = result["next_seq"]?.intValue,
               next > cursor {
                var remaining = Set((cursor + 1)...next)
                remaining.subtract(deliveredSeqs)
                if !remaining.isEmpty {
                    request.gatedResult = result
                    request.remaining = remaining
                    pending[res.id] = request
                    return
                }
            }
            completePending(res.id, result: .success(result))
        } else if let error = res.e {
            completePending(
                res.id,
                result: .failure(
                    ProtocolRPCError(
                        code: error.code,
                        message: error.message,
                        data: error.data
                    )
                )
            )
        } else {
            completePending(
                res.id,
                result: .failure(ConnectionError.transport("response without result or error"))
            )
        }
    }

    private func completePending(_ id: String, result: Result<JSONObject, Error>) {
        guard let request = pending.removeValue(forKey: id) else { return }
        request.timeoutTask?.cancel()
        request.continuation.resume(with: result)
    }

    private func releasePendingSync(for seq: Int) {
        for id in Array(pending.keys) {
            guard var request = pending[id],
                  request.gatedResult != nil,
                  request.remaining.remove(seq) != nil else { continue }
            if request.remaining.isEmpty, let result = request.gatedResult {
                pending.removeValue(forKey: id)
                request.timeoutTask?.cancel()
                request.continuation.resume(returning: result)
            } else {
                pending[id] = request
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
        for request in waiting.values {
            request.timeoutTask?.cancel()
            request.continuation.resume(throwing: error)
        }
    }

    private static func mapLinkError(_ error: Error) -> ConnectionError {
        if let linkError = error as? LinkError {
            switch linkError {
            case .InvalidConfig(let message):
                return .configuration(message)
            case .AlreadyConnected:
                return .transport("link client already connected")
            case .ConnectFailed(let message):
                return .transport(message)
            case .Stopped:
                return .transport("link client stopped")
            }
        }
        return .transport(error.localizedDescription)
    }

    private static func remaining(until deadline: Date) -> Duration? {
        let interval = deadline.timeIntervalSinceNow
        guard interval > 0 else { return nil }
        return .milliseconds(max(1, Int(interval * 1000)))
    }

    private static func seconds(_ duration: Duration) -> TimeInterval {
        let components = duration.components
        return Double(components.seconds) + Double(components.attoseconds) / 1e18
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
