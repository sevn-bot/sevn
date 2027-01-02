import CryptoKit
import Foundation
import SevnContracts

/// One transport of a single WebSocket connection (or an in-memory test double).
public protocol FrameTransport: Sendable {
    func send(_ text: String) async throws
    func receive() async throws -> String
    func close(code: Int, reason: String) async
}

public struct TransportClosed: Error, Equatable, Sendable {
    public let code: Int?
    public let reason: String

    public init(code: Int?, reason: String) {
        self.code = code
        self.reason = reason
    }
}

public enum ConnectionStatus: String, Equatable, Sendable {
    case idle
    case connecting
    case connected
    case reconnecting
    case unauthorized
    case incompatible
    case configuration
    case closed
}

public enum ConnectionUpdate: Equatable, Sendable {
    case status(ConnectionStatus)
    case frame(ProtocolFrame)
}

public enum ConnectionError: Error, Equatable, Sendable, LocalizedError {
    case notConnected
    case closed
    case unauthorized
    case incompatible
    case timeout
    case configuration(String)
    case transport(String)

    public var errorDescription: String? {
        switch self {
        case .notConnected: return "not connected"
        case .closed: return "connection closed"
        case .unauthorized: return "unauthorized"
        case .incompatible: return "incompatible host"
        case .timeout: return "connection timed out"
        case .configuration(let message): return message
        case .transport(let message): return message
        }
    }
}

extension ConnectionError {
    public var isConfiguration: Bool {
        if case .configuration = self { return true }
        return false
    }
}

public struct ProtocolRPCError: Error, Equatable, Sendable, LocalizedError {
    public let code: String
    public let message: String
    public let data: JSONObject?

    public init(code: String, message: String, data: JSONObject? = nil) {
        self.code = code
        self.message = message
        self.data = data
    }

    public var errorDescription: String? { message }
}

/// The protocol connection shared by the WebSocket client and the later sevn-link transport.
public protocol Connection: Sendable {
    func connect() async throws
    func close() async
    func request(method: String, params: JSONObject, opId: String?) async throws -> JSONObject
    func send(_ frame: ProtocolFrame) async throws
    func status() async -> ConnectionStatus
    func lastTerminalError() async -> ConnectionError?
    func updates() async -> AsyncStream<ConnectionUpdate>
    func setLastSeq(_ seq: Int) async
    func resetLastSeq(to seq: Int) async
    /// Why live screen video cannot open on this connection, if any.
    func liveVideoUnavailableReason() async -> String?
}

extension ConnectionError {
    static func mapped(from error: Error) -> ConnectionError {
        if let connectionError = error as? ConnectionError { return connectionError }
        if let closed = error as? TransportClosed {
            if closed.code == 4002 { return .incompatible }
            if closed.code == 4001 || closed.code == 4003 { return .unauthorized }
            if closed.reason == "connection timed out" { return .timeout }
            return .transport(closed.reason.isEmpty ? "connection closed" : closed.reason)
        }
        if let rpc = error as? ProtocolRPCError { return .transport(rpc.message) }
        return .transport(error.localizedDescription)
    }
}

func normalizeRequestParams(
    method: String,
    params: JSONObject,
    opId: String?
) -> JSONObject {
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
    return body
}

extension Connection {
    public func request(
        method: String,
        params: JSONObject = [:]
    ) async throws -> JSONObject {
        try await request(method: method, params: params, opId: nil)
    }

    public func lastTerminalError() async -> ConnectionError? { nil }

    public func updates() async -> AsyncStream<ConnectionUpdate> {
        AsyncStream { continuation in
            continuation.finish()
        }
    }

    public func setLastSeq(_ seq: Int) async {}
    public func resetLastSeq(to seq: Int) async {}
    public func liveVideoUnavailableReason() async -> String? { nil }
}

/// URLSession WebSocket transport: `ws://` / `wss://` with text frames.
public actor WebSocketFrameTransport: FrameTransport {
    private let task: URLSessionWebSocketTask
    private let session: URLSession

    public init(url: URL) {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = 30
        configuration.waitsForConnectivity = false
        let session = URLSession(configuration: configuration)
        self.session = session
        self.task = session.webSocketTask(with: url)
        self.task.resume()
    }

    public func send(_ text: String) async throws {
        do {
            try await task.send(.string(text))
        } catch {
            throw Self.mapped(error, task: task)
        }
    }

    public func receive() async throws -> String {
        do {
            switch try await task.receive() {
            case .string(let text):
                return text
            case .data(let data):
                return String(decoding: data, as: UTF8.self)
            @unknown default:
                throw TransportClosed(code: nil, reason: "unknown websocket message")
            }
        } catch let closed as TransportClosed {
            throw closed
        } catch {
            throw Self.mapped(error, task: task)
        }
    }

    public func close(code: Int, reason: String) async {
        let closeCode = URLSessionWebSocketTask.CloseCode(rawValue: code) ?? .normalClosure
        task.cancel(with: closeCode, reason: Data(reason.utf8))
        session.invalidateAndCancel()
    }

    private static func mapped(_ error: Error, task: URLSessionWebSocketTask) -> Error {
        let raw = task.closeCode.rawValue
        if raw != 0 {
            let reasonData = task.closeReason ?? Data()
            let reason = String(decoding: reasonData, as: UTF8.self)
            return TransportClosed(code: raw, reason: reason.isEmpty ? "connection closed" : reason)
        }
        if let urlError = error as? URLError {
            if urlError.code == .timedOut {
                return TransportClosed(code: nil, reason: "connection timed out")
            }
            return TransportClosed(code: nil, reason: urlError.localizedDescription)
        }
        return TransportClosed(code: nil, reason: error.localizedDescription)
    }
}

/// Paired-device WebSocket authentication (plan 0090 D2, 0055 D3).
public struct DeviceAuthConfiguration: Sendable {
    public let deviceID: String
    public let expectedHostID: String
    public let hostPublicKey: Data
    public let hostFingerprint: String
    public let deviceKey: DeviceSigningKey
    public let origin: String

    public init(
        deviceID: String,
        expectedHostID: String,
        hostPublicKey: Data,
        hostFingerprint: String,
        deviceKey: DeviceSigningKey,
        origin: String
    ) {
        self.deviceID = deviceID
        self.expectedHostID = expectedHostID
        self.hostPublicKey = hostPublicKey
        self.hostFingerprint = hostFingerprint
        self.deviceKey = deviceKey
        self.origin = origin
    }
}

/// `SevnKit.Connection` (D3): WebSocket to `ws://127.0.0.1:<port>/ws` with the token file.
public actor WebSocketConnection: Connection {
    private let url: URL
    private let tokenProvider: @Sendable () async throws -> String
    private let client: String
    private let device: String
    private let caps: [String]
    private let deviceAuth: DeviceAuthConfiguration?
    private let transportFactory: @Sendable (URL) -> any FrameTransport
    private let reconnectBaseMillis: UInt64
    private let reconnectMaxMillis: UInt64
    private let handshakeTimeout: Duration
    private let requestTimeout: Duration
    private let handshakeTimeoutProvider: (@Sendable () -> Duration)?
    private let requestTimeoutProvider: (@Sendable (String) -> Duration)?

    private var currentStatus: ConnectionStatus = .idle
    private var observers: [UUID: AsyncStream<ConnectionUpdate>.Continuation] = [:]
    private var pending: [String: CheckedContinuation<JSONObject, Error>] = [:]
    private var requestTimeoutTasks: [String: Task<Void, Never>] = [:]
    private var handshakeWaiters: [CheckedContinuation<Void, Error>] = []
    private var welcomeCont: CheckedContinuation<Void, Error>?
    private var receiveFailure: ConnectionError?
    private var terminalError: ConnectionError?
    private var runTask: Task<Void, Never>?
    private var runGeneration = 0
    private var currentTransport: (any FrameTransport)?
    private var shouldRun = false
    private var everConnected = false
    private var welcomed = false
    private var nextID = 1
    private var lastSeq = 0
    private var lastCloseCode: Int?
    private let profileError: HostProfileError?

    public init(
        url: URL,
        tokenProvider: @escaping @Sendable () async throws -> String,
        client: String = "apple-macos",
        device: String = "dev_apple",
        caps: [String] = ["files"],
        transportFactory: @escaping @Sendable (URL) -> any FrameTransport = { url in
            WebSocketFrameTransport(url: url)
        },
        reconnectBaseMillis: UInt64 = 500,
        reconnectMaxMillis: UInt64 = 10_000,
        profileError: HostProfileError? = nil,
        handshakeTimeout: Duration = .seconds(10),
        requestTimeout: Duration = .seconds(30),
        deviceAuth: DeviceAuthConfiguration? = nil,
        handshakeTimeoutProvider: (@Sendable () -> Duration)? = nil,
        requestTimeoutProvider: (@Sendable (String) -> Duration)? = nil
    ) {
        self.url = url
        self.tokenProvider = tokenProvider
        self.client = client
        self.device = device
        self.caps = caps
        self.deviceAuth = deviceAuth
        self.transportFactory = transportFactory
        self.reconnectBaseMillis = reconnectBaseMillis
        self.reconnectMaxMillis = reconnectMaxMillis
        self.profileError = profileError
        self.handshakeTimeout = handshakeTimeout
        self.requestTimeout = requestTimeout
        self.handshakeTimeoutProvider = handshakeTimeoutProvider
        self.requestTimeoutProvider = requestTimeoutProvider
    }

    public init(
        profile: HostProfile,
        client: String = "apple-macos",
        device: String = "dev_apple",
        caps: [String] = ["files"],
        transportFactory: @escaping @Sendable (URL) -> any FrameTransport = { url in
            WebSocketFrameTransport(url: url)
        },
        reconnectBaseMillis: UInt64 = 500,
        reconnectMaxMillis: UInt64 = 10_000,
        handshakeTimeout: Duration = .seconds(10),
        requestTimeout: Duration = .seconds(30),
        handshakeTimeoutProvider: (@Sendable () -> Duration)? = nil,
        requestTimeoutProvider: (@Sendable (String) -> Duration)? = nil
    ) {
        let url = URL(string: profile.url) ?? URL(string: "ws://127.0.0.1:8787/ws")!
        let source = profile.tokenSource
        let validationError = HostProfile.validationError(for: profile)
        self.init(
            url: url,
            tokenProvider: {
                try await TokenResolver.token(for: source)
            },
            client: client,
            device: device,
            caps: caps,
            transportFactory: transportFactory,
            reconnectBaseMillis: reconnectBaseMillis,
            reconnectMaxMillis: reconnectMaxMillis,
            profileError: validationError,
            handshakeTimeout: handshakeTimeout,
            requestTimeout: requestTimeout,
            handshakeTimeoutProvider: handshakeTimeoutProvider,
            requestTimeoutProvider: requestTimeoutProvider
        )
    }

    public init(
        url: URL,
        token: String,
        client: String = "apple-macos",
        device: String = "dev_apple",
        caps: [String] = ["files"],
        transportFactory: @escaping @Sendable (URL) -> any FrameTransport = { url in
            WebSocketFrameTransport(url: url)
        },
        reconnectBaseMillis: UInt64 = 500,
        reconnectMaxMillis: UInt64 = 10_000,
        handshakeTimeout: Duration = .seconds(10),
        requestTimeout: Duration = .seconds(30),
        handshakeTimeoutProvider: (@Sendable () -> Duration)? = nil,
        requestTimeoutProvider: (@Sendable (String) -> Duration)? = nil
    ) {
        self.init(
            url: url,
            tokenProvider: { token },
            client: client,
            device: device,
            caps: caps,
            transportFactory: transportFactory,
            reconnectBaseMillis: reconnectBaseMillis,
            reconnectMaxMillis: reconnectMaxMillis,
            handshakeTimeout: handshakeTimeout,
            requestTimeout: requestTimeout,
            handshakeTimeoutProvider: handshakeTimeoutProvider,
            requestTimeoutProvider: requestTimeoutProvider
        )
    }

    public func status() -> ConnectionStatus {
        currentStatus
    }

    public func lastTerminalError() -> ConnectionError? {
        terminalError
    }

    public func updates() -> AsyncStream<ConnectionUpdate> {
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
        if let profileError {
            throw profileError
        }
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
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            if currentStatus == .connected {
                continuation.resume()
            } else {
                handshakeWaiters.append(continuation)
            }
        }
    }

    public func close() async {
        shouldRun = false
        runGeneration += 1
        let activeRun = runTask
        activeRun?.cancel()
        runTask = nil
        if let transport = currentTransport {
            await transport.close(code: 1000, reason: "closed")
        }
        currentTransport = nil
        if let activeRun {
            await activeRun.value
        }
        finishHandshake(.closed)
        failPending(ConnectionError.closed)
        receiveFailure = nil
        terminalError = nil
        welcomed = false
        everConnected = false
        lastCloseCode = nil
        if let continuation = welcomeCont {
            welcomeCont = nil
            continuation.resume(throwing: ConnectionError.closed)
        }
        setStatus(.closed)
    }

    public func send(_ frame: ProtocolFrame) async throws {
        guard currentStatus == .connected, let transport = currentTransport else {
            throw ConnectionError.notConnected
        }
        do {
            try await transport.send(try FrameCodec.encode(frame))
        } catch {
            throw Self.mappedConnectionError(error)
        }
    }

    public func request(
        method: String,
        params: JSONObject,
        opId: String?
    ) async throws -> JSONObject {
        try await performRequest(method: method, params: params, opId: opId)
    }

    private func performRequest(
        method: String,
        params: JSONObject,
        opId: String?
    ) async throws -> JSONObject {
        guard currentStatus == .connected, let transport = currentTransport else {
            throw ConnectionError.notConnected
        }
        let body = normalizeRequestParams(method: method, params: params, opId: opId)
        let id = String(nextID)
        nextID += 1
        let req = Req(id: id, m: method, p: body)
        let text = try FrameCodec.encode(.req(req))
        let timeout = requestTimeoutProvider?(method) ?? requestTimeout
        return try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<JSONObject, Error>) in
            pending[id] = continuation
            requestTimeoutTasks[id] = Task { [weak self] in
                do {
                    try await Task.sleep(for: timeout)
                } catch {
                    return
                }
                await self?.timeoutRequest(id)
            }
            Task { [weak self, transport] in
                do {
                    try await transport.send(text)
                } catch {
                    await self?.failRequest(id, error: Self.preservedTransportError(error))
                }
            }
        }
    }

    private func failRequest(_ id: String, error: Error) {
        if let continuation = pending.removeValue(forKey: id) {
            requestTimeoutTasks.removeValue(forKey: id)?.cancel()
            continuation.resume(throwing: error)
        }
    }

    private func timeoutRequest(_ id: String) {
        guard let continuation = pending.removeValue(forKey: id) else { return }
        requestTimeoutTasks.removeValue(forKey: id)?.cancel()
        continuation.resume(throwing: ConnectionError.timeout)
    }

    private func runLoop(generation: Int) async {
        var attempt = 0
        while shouldRun && runGeneration == generation {
            if !Task.isCancelled {
                setStatus(everConnected || attempt > 0 ? .reconnecting : .connecting)
            }
            let transport = transportFactory(url)
            currentTransport = transport
            welcomed = false
            lastCloseCode = nil
            receiveFailure = nil
            let recvTask = Task { [weak self] in
                await self?.receiveLoop(transport)
            }
            do {
                if let deviceAuth {
                    let hello = Hello(
                        caps: caps,
                        client: client,
                        device: deviceAuth.deviceID,
                        last_seq: lastSeq,
                        origin: deviceAuth.origin,
                        proto: [1, 1]
                    )
                    try await transport.send(try FrameCodec.encode(.hello(hello)))
                } else {
                    let token: String
                    do {
                        token = try await tokenProvider()
                    } catch {
                        throw Self.tokenConfigurationError(error)
                    }
                    let hello = Hello(
                        caps: caps,
                        client: client,
                        device: device,
                        last_seq: lastSeq,
                        proto: [1, 1]
                    )
                    try await transport.send(try FrameCodec.encode(.hello(hello)))
                    try await transport.send(
                        try FrameCodec.encode(.authToken(AuthToken(token: token)))
                    )
                }
                try await waitForWelcome()
                attempt = 0
                await recvTask.value
            } catch {
                let mapped = ConnectionError.mapped(from: error)
                await transport.close(code: 1000, reason: "dial_failed")
                await recvTask.value
                if runGeneration != generation {
                    currentTransport = nil
                    break
                }
                if mapped.isConfiguration {
                    currentTransport = nil
                    finishHandshake(mapped)
                    setTerminal(mapped)
                    shouldRun = false
                    runTask = nil
                    break
                }
                if !everConnected {
                    currentTransport = nil
                    if mapped == .unauthorized || mapped == .incompatible || mapped == .timeout {
                        finishHandshake(mapped)
                        setTerminal(mapped)
                        shouldRun = false
                        runTask = nil
                        break
                    }
                    // The host may still be starting (or restarting): keep the connect()
                    // caller waiting and retry with backoff until it answers or we stop.
                }
            }
            currentTransport = nil
            if !shouldRun || runGeneration != generation { break }
            let code = lastCloseCode ?? 0
            if code == 4001 || code == 4003 {
                setStatus(.unauthorized)
                finishHandshake(.unauthorized)
                shouldRun = false
                runTask = nil
                break
            }
            if code == 4002 {
                setStatus(.incompatible)
                finishHandshake(.incompatible)
                shouldRun = false
                runTask = nil
                break
            }
            attempt += 1
            if Task.isCancelled { break }
            setStatus(.reconnecting)
            let shift = UInt64(min(attempt - 1, 10))
            let base = min(reconnectMaxMillis, reconnectBaseMillis << shift)
            let delay = attempt == 1 ? reconnectBaseMillis : base
            if delay > 0 {
                try? await Task.sleep(nanoseconds: delay * 1_000_000)
            }
            if Task.isCancelled || !shouldRun || runGeneration != generation { break }
        }
        if !shouldRun {
            if currentStatus == .connecting || currentStatus == .reconnecting {
                setStatus(.closed)
            }
        }
    }

    private func waitForWelcome() async throws {
        if welcomed { return }
        if let receiveFailure { throw receiveFailure }
        let timeout = handshakeTimeoutProvider?() ?? handshakeTimeout
        let timeoutTask = Task { [weak self] in
            do {
                try await Task.sleep(for: timeout)
            } catch {
                return
            }
            await self?.timeoutWelcome()
        }
        defer { timeoutTask.cancel() }
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            if welcomed {
                continuation.resume()
                return
            }
            if let receiveFailure {
                continuation.resume(throwing: receiveFailure)
                return
            }
            welcomeCont = continuation
        }
    }

    private func timeoutWelcome() {
        guard !welcomed, let continuation = welcomeCont else { return }
        welcomeCont = nil
        receiveFailure = .timeout
        continuation.resume(throwing: ConnectionError.timeout)
    }

    private func receiveLoop(_ transport: any FrameTransport) async {
        do {
            while true {
                let text = try await transport.receive()
                let frame = try FrameCodec.decode(text)
                await handle(frame: frame)
                if Task.isCancelled { return }
            }
        } catch {
            receiveEnded(error: Self.mappedTransportError(error))
        }
    }

    private func receiveEnded(error: Error) {
        if let closed = error as? TransportClosed {
            lastCloseCode = closed.code
        }
        let mapped = ConnectionError.mapped(from: error)
        if !welcomed {
            receiveFailure = mapped
        }
        if let continuation = welcomeCont {
            welcomeCont = nil
            continuation.resume(throwing: mapped)
        }
        failPending(error)
    }

    private func handle(frame: ProtocolFrame) async {
        switch frame {
        case .welcome(let welcome):
            if !welcomed {
                welcomed = true
                everConnected = true
                setStatus(.connected)
                if let continuation = welcomeCont {
                    welcomeCont = nil
                    continuation.resume()
                }
                finishHandshake(nil)
            }
            emit(.frame(.welcome(welcome)))
        case .challenge(let challenge):
            if let deviceAuth, !welcomed {
                await answerDeviceChallenge(challenge, auth: deviceAuth)
                return
            }
            emit(.frame(frame))
            shouldRun = false
            setStatus(.unauthorized)
            finishHandshake(.unauthorized)
            failPending(ConnectionError.unauthorized)
            if let transport = currentTransport {
                await transport.close(code: 1000, reason: "token required")
            }
        case .res(let res):
            guard let continuation = pending.removeValue(forKey: res.id) else { return }
            requestTimeoutTasks.removeValue(forKey: res.id)?.cancel()
            if let result = res.r {
                continuation.resume(returning: result)
            } else if let error = res.e {
                continuation.resume(
                    throwing: ProtocolRPCError(
                        code: error.code,
                        message: error.message,
                        data: error.data
                    )
                )
            } else {
                continuation.resume(
                    throwing: ConnectionError.transport("response without result or error")
                )
            }
        case .evt, .tick, .pairComplete, .paired, .deviceCaps, .deviceCall,
             .deviceCancel, .deviceResult, .streamOpen, .streamClose, .req,
             .hello, .authToken, .authDevice:
            emit(.frame(frame))
        }
    }

    private func answerDeviceChallenge(
        _ challenge: Challenge,
        auth: DeviceAuthConfiguration
    ) async {
        guard challenge.host == auth.expectedHostID,
              let nonce = try? Base64URL.decode(challenge.nonce),
              nonce.count == 32,
              let signature = try? Base64URL.decode(challenge.host_sig),
              let hostKey = try? Curve25519.Signing.PublicKey(rawRepresentation: auth.hostPublicKey) else {
            await failDeviceAuth()
            return
        }
        let challengeMessage = HandshakeVectorLayout.challengeMessage(
            nonce: nonce,
            origin: auth.origin
        )
        guard hostKey.isValidSignature(signature, for: challengeMessage) else {
            await failDeviceAuth()
            return
        }
        let authMessage = HandshakeVectorLayout.authMessage(
            nonce: nonce,
            origin: auth.origin,
            hostFingerprint: auth.hostFingerprint
        )
        guard let deviceSignature = try? auth.deviceKey.sign(authMessage),
              let transport = currentTransport else {
            await failDeviceAuth()
            return
        }
        do {
            let frame = AuthDevice(device_sig: Base64URL.encode(deviceSignature))
            try await transport.send(try FrameCodec.encode(.authDevice(frame)))
            emit(.frame(.challenge(challenge)))
        } catch {
            await failDeviceAuth()
        }
    }

    private func failDeviceAuth() async {
        shouldRun = false
        setStatus(.unauthorized)
        finishHandshake(.unauthorized)
        failPending(ConnectionError.unauthorized)
        if let transport = currentTransport {
            await transport.close(code: 1000, reason: "unauthorized")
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
        handshakeWaiters = []
        for waiter in waiters {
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
        let timers = requestTimeoutTasks
        requestTimeoutTasks = [:]
        for timer in timers.values {
            timer.cancel()
        }
        for continuation in waiting.values {
            continuation.resume(throwing: error)
        }
    }

    private static func mappedTransportError(_ error: Error) -> Error {
        if let closed = error as? TransportClosed { return closed }
        return TransportClosed(code: nil, reason: error.localizedDescription)
    }

    private static func tokenConfigurationError(_ error: Error) -> ConnectionError {
        if let missing = error as? TokenFile.MissingToken {
            return .configuration("host token unavailable: \(missing.path)")
        }
        if let profileError = error as? HostProfileError {
            return .configuration(profileError.errorDescription ?? "host configuration error")
        }
        return .configuration(
            "host token unavailable: \(error.localizedDescription)"
        )
    }

    private static func preservedTransportError(_ error: Error) -> Error {
        if error is TransportClosed || error is ConnectionError { return error }
        return TransportClosed(code: nil, reason: error.localizedDescription)
    }

    private static func mappedConnectionError(_ error: Error) -> ConnectionError {
        if let connectionError = error as? ConnectionError { return connectionError }
        if let closed = error as? TransportClosed {
            return .transport(closed.reason)
        }
        return .transport(error.localizedDescription)
    }
}
