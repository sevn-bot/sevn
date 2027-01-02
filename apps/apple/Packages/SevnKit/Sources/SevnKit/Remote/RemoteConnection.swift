import Foundation
import SevnContracts

/// Edge peer signalling transport for the sevn-link client (plan 0090 D2, plan 0080 D4).
///
/// Authenticates with the paired device key (`sevn-v1|peer|...`), waits for the host's
/// acceptance, then relays the WebRTC offer/answer/candidate frames over the edge peer socket.
public protocol HostCandidateDelivering: AnyObject, Sendable {
    func addHostCandidateObserver(_ handler: @escaping @Sendable (String) -> Void) async -> UUID
    func removeHostCandidateObserver(_ id: UUID) async
}

/// A relay credential set fetched from the edge for one connection attempt.
public struct EdgeRelayCredentials: Equatable, Sendable, CustomStringConvertible, CustomDebugStringConvertible {
    public let hostID: String
    public let deviceID: String
    public let urls: [String]
    public let username: String
    public let credential: String
    public let ttl: UInt64

    public init(
        hostID: String,
        deviceID: String,
        urls: [String],
        username: String,
        credential: String,
        ttl: UInt64
    ) {
        self.hostID = hostID
        self.deviceID = deviceID
        self.urls = urls
        self.username = username
        self.credential = credential
        self.ttl = ttl
    }

    public var description: String {
        "EdgeRelayCredentials(hostID: \(hostID), deviceID: \(deviceID), urls: \(urls), ttl: \(ttl), username: <redacted>, credential: <redacted>)"
    }

    public var debugDescription: String { description }
}

struct RelayTurnResponse: Sendable {
    let statusCode: Int
    let data: Data
}

typealias RelayTurnFetcher = @Sendable (URLRequest) async throws -> RelayTurnResponse

/// Signalling that can issue fresh TURN credentials for each relay attempt.
public protocol RelayCredentialsDelivering: AnyObject, Sendable {
    func relayCredentials() async throws -> EdgeRelayCredentials
}

protocol TimeoutAwareConnecting: Connection {
    func connect(within timeout: Duration) async throws
}

protocol TimeoutAwareRelayCredentialsDelivering: RelayCredentialsDelivering {
    func relayCredentials(within timeout: Duration) async throws -> EdgeRelayCredentials
}

public actor EdgePeerSignallingConnection: Connection, HostCandidateDelivering, RelayCredentialsDelivering, TimeoutAwareConnecting, TimeoutAwareRelayCredentialsDelivering {
    static let maxTurnResponseBytes = 16 * 1024
    static let socketOpenBudget: Duration = .seconds(8)
    static let acceptedBudget: Duration = .seconds(15)
    static let defaultConnectBudget: Duration = .seconds(23)

    private let profile: RemoteHostProfile
    private let signingKey: DeviceSigningKey
    private let hostPublicKey: Data
    private let relayFetcher: RelayTurnFetcher?
    private let relayFetchTimeout: Duration
    private var socket: PairingSocket?
    private var receiveTask: Task<Void, Never>?
    private var currentStatus: ConnectionStatus = .idle
    private var observers: [UUID: AsyncStream<ConnectionUpdate>.Continuation] = [:]
    private var lastSeqValue = 0
    private var connectWaiter: (id: UUID, continuation: CheckedContinuation<Void, Error>)?
    private var connectFailure: ConnectionError?
    private let onHelloSent: (@Sendable () async -> Void)?
    private var offerWaiter: (
        id: UUID,
        continuation: CheckedContinuation<(String, [String]), Error>
    )?
    private var offerCandidates: [String] = []
    private var candidateObservers: [UUID: @Sendable (String) -> Void] = [:]
    private var unobservedCandidates: [String] = []

    public init(
        profile: RemoteHostProfile,
        signingKey: DeviceSigningKey,
        hostPublicKey: Data
    ) {
        self.profile = profile
        self.signingKey = signingKey
        self.hostPublicKey = hostPublicKey
        self.onHelloSent = nil
        self.relayFetcher = nil
        self.relayFetchTimeout = .seconds(8)
    }

    init(
        profile: RemoteHostProfile,
        signingKey: DeviceSigningKey,
        hostPublicKey: Data,
        onHelloSent: (@Sendable () async -> Void)? = nil,
        relayFetcher: RelayTurnFetcher? = nil,
        relayFetchTimeout: Duration = .seconds(8)
    ) {
        self.profile = profile
        self.signingKey = signingKey
        self.hostPublicKey = hostPublicKey
        self.onHelloSent = onHelloSent
        self.relayFetcher = relayFetcher
        self.relayFetchTimeout = relayFetchTimeout
    }

    public func status() async -> ConnectionStatus {
        currentStatus
    }

    public func lastTerminalError() async -> ConnectionError? {
        nil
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

    private func setStatus(_ next: ConnectionStatus) {
        guard currentStatus != next else { return }
        currentStatus = next
        for continuation in observers.values {
            continuation.yield(.status(next))
        }
    }

    public func addHostCandidateObserver(
        _ handler: @escaping @Sendable (String) -> Void
    ) async -> UUID {
        let id = UUID()
        candidateObservers[id] = handler
        let pending = unobservedCandidates
        unobservedCandidates.removeAll()
        for candidate in pending {
            handler(candidate)
        }
        return id
    }

    public func removeHostCandidateObserver(_ id: UUID) async {
        candidateObservers.removeValue(forKey: id)
    }

    private func deliver(candidate: String) {
        if candidateObservers.isEmpty {
            unobservedCandidates.append(candidate)
            return
        }
        for observer in candidateObservers.values {
            observer(candidate)
        }
    }

    public func setLastSeq(_ seq: Int) async {
        lastSeqValue = seq
    }

    public func resetLastSeq(to seq: Int) async {
        lastSeqValue = max(0, seq)
    }

    public func liveVideoUnavailableReason() async -> String? {
        nil
    }

    public func relayCredentials() async throws -> EdgeRelayCredentials {
        try await relayCredentials(within: relayFetchTimeout)
    }

    func relayCredentials(within timeout: Duration) async throws -> EdgeRelayCredentials {
        guard currentStatus == .connected else {
            throw ConnectionError.notConnected
        }
        guard timeout > .zero else {
            throw ConnectionError.timeout
        }
        guard let edgeURL = profile.resolvedEdgeURL else {
            throw ConnectionError.configuration("edge profile has no edge URL")
        }
        let request = try Self.relayRequest(
            edgeURL: edgeURL,
            hostID: profile.hostID,
            deviceID: profile.deviceID
        )
        let fetch = relayFetcher ?? Self.defaultRelayFetch
        let fetchTimeout = timeout < relayFetchTimeout ? timeout : relayFetchTimeout
        let response: RelayTurnResponse
        do {
            response = try await Self.fetchRelayResponse(
                request: request,
                timeout: fetchTimeout,
                fetch: fetch
            )
        } catch let error as ConnectionError {
            throw error
        } catch is CancellationError {
            throw ConnectionError.closed
        } catch {
            throw ConnectionError.transport("turn_failed")
        }
        guard currentStatus == .connected else {
            throw ConnectionError.notConnected
        }
        return try Self.parseRelayResponse(
            response,
            hostID: profile.hostID,
            deviceID: profile.deviceID
        )
    }

    static func relayRequest(
        edgeURL: URL,
        hostID: String,
        deviceID: String
    ) throws -> URLRequest {
        guard let components = URLComponents(url: edgeURL, resolvingAgainstBaseURL: false),
              let host = components.host,
              !host.isEmpty,
              components.user == nil,
              components.password == nil,
              components.fragment == nil,
              let scheme = components.scheme?.lowercased() else {
            throw ConnectionError.transport("turn_failed")
        }
        let httpScheme: String
        switch scheme {
        case "https", "wss":
            httpScheme = "https"
        case "http", "ws":
            guard Self.isLoopbackHost(host) else {
                throw ConnectionError.transport("turn_failed")
            }
            httpScheme = "http"
        default:
            throw ConnectionError.transport("turn_failed")
        }
        let path = EdgeURLPathPrefix.trimmed(from: components)
        var target = URLComponents()
        target.scheme = httpScheme
        target.host = host
        target.port = components.port
        target.percentEncodedPath = path + "/v1/turn"
        guard let url = target.url else {
            throw ConnectionError.transport("turn_failed")
        }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(
            withJSONObject: ["host_id": hostID, "device_id": deviceID],
            options: [.sortedKeys]
        )
        request.cachePolicy = .reloadIgnoringLocalCacheData
        return request
    }

    static func parseRelayResponse(
        _ response: RelayTurnResponse,
        hostID: String,
        deviceID: String
    ) throws -> EdgeRelayCredentials {
        if response.statusCode == 403 {
            throw ConnectionError.transport("peer_retry")
        }
        guard response.statusCode == 200,
              response.data.count <= maxTurnResponseBytes else {
            throw ConnectionError.transport("turn_failed")
        }
        struct Payload: Decodable {
            let urls: [String]?
            let username: String?
            let credential: String?
            let ttl: Int?
        }
        guard let payload = try? JSONDecoder().decode(Payload.self, from: response.data),
              let urls = payload.urls,
              !urls.isEmpty,
              urls.allSatisfy({ url in
                  let trimmed = url.trimmingCharacters(in: .whitespacesAndNewlines)
                  guard !trimmed.isEmpty else { return false }
                  let lowered = trimmed.lowercased()
                  return lowered.hasPrefix("turn:") || lowered.hasPrefix("turns:")
              }),
              let username = payload.username,
              !username.isEmpty,
              let credential = payload.credential,
              !credential.isEmpty else {
            throw ConnectionError.transport("turn_failed")
        }
        let ttl = payload.ttl ?? 3600
        guard ttl > 0, ttl <= 3600 else {
            throw ConnectionError.transport("turn_failed")
        }
        return EdgeRelayCredentials(
            hostID: hostID,
            deviceID: deviceID,
            urls: urls,
            username: username,
            credential: credential,
            ttl: UInt64(ttl)
        )
    }

    private static func isLoopbackHost(_ host: String) -> Bool {
        let normalized = host.lowercased()
            .trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        if normalized == "localhost" || normalized == "::1" {
            return true
        }
        let parts = normalized.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4, Int(parts[0]) == 127 else { return false }
        return parts.allSatisfy { part in
            guard let value = Int(part) else { return false }
            return (0...255).contains(value)
        }
    }

    private static func fetchRelayResponse(
        request: URLRequest,
        timeout: Duration,
        fetch: @escaping RelayTurnFetcher
    ) async throws -> RelayTurnResponse {
        let race = RelayFetchRace()
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<RelayTurnResponse, Error>) in
                race.install(continuation)
                let fetchTask = Task {
                    do {
                        let response = try await fetch(request)
                        race.finish(.success(response))
                    } catch {
                        race.finish(.failure(ConnectionError.transport("turn_failed")))
                    }
                }
                let timeoutTask = Task {
                    do {
                        try await Task.sleep(for: timeout)
                    } catch {
                        return
                    }
                    race.finish(.failure(ConnectionError.transport("turn_failed")))
                }
                race.setTasks([fetchTask, timeoutTask])
            }
        } onCancel: {
            race.finish(.failure(CancellationError()))
        }
    }

    private static func defaultRelayFetch(_ request: URLRequest) async throws -> RelayTurnResponse {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = 8
        configuration.timeoutIntervalForResource = 12
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        let delegate = RelayRedirectBlocker()
        let session = URLSession(
            configuration: configuration,
            delegate: delegate,
            delegateQueue: nil
        )
        defer { session.invalidateAndCancel() }
        let (bytes, response) = try await session.bytes(for: request, delegate: delegate)
        guard let http = response as? HTTPURLResponse else {
            throw ConnectionError.transport("turn_failed")
        }
        if http.statusCode != 200 {
            return RelayTurnResponse(statusCode: http.statusCode, data: Data())
        }
        var data = Data()
        data.reserveCapacity(2048)
        for try await byte in bytes {
            guard data.count < Self.maxTurnResponseBytes else {
                throw ConnectionError.transport("turn_failed")
            }
            data.append(byte)
        }
        return RelayTurnResponse(statusCode: http.statusCode, data: data)
    }

    public func connect() async throws {
        try await connect(within: Self.defaultConnectBudget)
    }

    func connect(within timeout: Duration) async throws {
        guard currentStatus != .connected else { return }
        guard timeout > .zero else {
            throw ConnectionError.timeout
        }
        guard !Task.isCancelled else {
            throw CancellationError()
        }
        guard let edgeURL = profile.resolvedEdgeURL else {
            throw ConnectionError.configuration("edge profile has no edge URL")
        }
        if let previous = self.socket {
            invalidateSocket(previous)
        }
        connectFailure = nil
        setStatus(.connecting)
        let deadline = Date().addingTimeInterval(Self.seconds(timeout))
        let url = try EdgeWebSocketPairingClient.peerURL(edgeURL: edgeURL, hostID: profile.hostID)
        let socket = PairingSocket(url: url)
        self.socket = socket
        receiveTask = Task { [weak self, socket] in
            await self?.receiveLoop(socket)
        }
        let openRemaining = Self.remaining(until: deadline) ?? .zero
        if openRemaining <= .zero {
            invalidateSocket(socket)
            setStatus(.closed)
            throw ConnectionError.timeout
        }
        let openBudget = openRemaining < Self.socketOpenBudget ? openRemaining : Self.socketOpenBudget
        let opened = await socket.waitOpen(timeout: openBudget)
        guard opened else {
            let timedOut = Task.isCancelled || Self.remaining(until: deadline) == nil
            invalidateSocket(socket)
            setStatus(.closed)
            if Task.isCancelled {
                throw CancellationError()
            }
            throw timedOut ? ConnectionError.timeout : ConnectionError.transport("edge_unreachable")
        }
        if Task.isCancelled {
            invalidateSocket(socket)
            setStatus(.closed)
            throw CancellationError()
        }
        guard self.socket === socket else {
            socket.close()
            throw ConnectionError.closed
        }
        let ts = Int(Date().timeIntervalSince1970)
        var nonceBytes = [UInt8](repeating: 0, count: 16)
        var generator = SystemRandomNumberGenerator()
        for index in nonceBytes.indices {
            nonceBytes[index] = UInt8.random(in: 0...255, using: &generator)
        }
        let nonce = Base64URL.encode(Data(nonceBytes))
        let message = HandshakeVectorLayout.peerHelloMessage(
            hostID: profile.hostID,
            deviceID: profile.deviceID,
            ts: ts,
            nonce: nonce
        )
        let signature: Data
        do {
            signature = try signingKey.sign(message)
        } catch {
            invalidateSocket(socket)
            failPending(ConnectionError.unauthorized)
            setStatus(.closed)
            throw ConnectionError.unauthorized
        }
        let hello: JSONObject = [
            "t": .string("hello"),
            "device_id": .string(profile.deviceID),
            "ts": .int(ts),
            "nonce": .string(nonce),
            "sig": .string(Base64URL.encode(signature)),
        ]
        do {
            try await socket.send(try DirectWebSocketPairingClient.encode(hello))
        } catch {
            invalidateSocket(socket)
            failPending(ConnectionError.transport("signalling_failed"))
            setStatus(.closed)
            throw ConnectionError.transport("signalling_failed")
        }
        if let onHelloSent {
            await onHelloSent()
        }
        if Task.isCancelled {
            invalidateSocket(socket)
            setStatus(.closed)
            throw CancellationError()
        }
        guard self.socket === socket else {
            socket.close()
            throw ConnectionError.closed
        }
        let acceptedRemaining = Self.remaining(until: deadline) ?? .zero
        if acceptedRemaining <= .zero {
            invalidateSocket(socket)
            setStatus(.closed)
            throw ConnectionError.timeout
        }
        let acceptedBudget = acceptedRemaining < Self.acceptedBudget
            ? acceptedRemaining
            : Self.acceptedBudget
        do {
            try await waitForAccepted(timeout: acceptedBudget)
            guard self.socket === socket else { throw ConnectionError.closed }
            setStatus(.connected)
        } catch {
            let mapped = error as? ConnectionError
                ?? (error is CancellationError ? ConnectionError.closed : ConnectionError.mapped(from: error))
            if self.socket === socket {
                invalidateSocket(socket)
                failPending(mapped)
                setStatus(.closed)
            }
            if error is CancellationError {
                throw CancellationError()
            }
            throw error
        }
    }

    private func invalidateSocket(_ socket: PairingSocket) {
        guard self.socket === socket else { return }
        self.socket = nil
        receiveTask?.cancel()
        receiveTask = nil
        socket.close()
    }

    private func waitForAccepted(timeout: Duration) async throws {
        if currentStatus == .connected { return }
        if let failure = connectFailure {
            connectFailure = nil
            throw failure
        }
        if Task.isCancelled {
            throw CancellationError()
        }
        let id = UUID()
        let timer = Task { [weak self] in
            try? await Task.sleep(for: timeout)
            await self?.timeoutConnect(id)
        }
        defer { timer.cancel() }
        do {
            try await withTaskCancellationHandler {
                try await withCheckedThrowingContinuation { continuation in
                    if currentStatus == .connected {
                        continuation.resume()
                        return
                    }
                    // A rejection, retry or socket close can arrive before this waiter is installed.
                    if let failure = connectFailure {
                        connectFailure = nil
                        continuation.resume(throwing: failure)
                        return
                    }
                    if Task.isCancelled {
                        continuation.resume(throwing: CancellationError())
                        return
                    }
                    connectWaiter = (id, continuation)
                }
            } onCancel: {
                Task { await self.cancelConnect(id) }
            }
        } catch {
            if let waiter = connectWaiter, waiter.id == id {
                connectWaiter = nil
            }
            throw error
        }
    }

    private func recordConnectFailure(_ error: ConnectionError) {
        if let waiter = connectWaiter {
            connectWaiter = nil
            waiter.continuation.resume(throwing: error)
        } else if connectFailure == nil {
            connectFailure = error
        }
    }

    private func timeoutConnect(_ id: UUID) {
        guard let waiter = connectWaiter, waiter.id == id else { return }
        connectWaiter = nil
        if let socket = self.socket {
            invalidateSocket(socket)
        }
        setStatus(.closed)
        waiter.continuation.resume(throwing: ConnectionError.timeout)
    }

    private func cancelConnect(_ id: UUID) {
        guard let waiter = connectWaiter, waiter.id == id else { return }
        connectWaiter = nil
        if let socket = self.socket {
            invalidateSocket(socket)
        }
        setStatus(.closed)
        waiter.continuation.resume(throwing: CancellationError())
    }

    private func receiveLoop(_ socket: PairingSocket) async {
        while let text = await socket.receive() {
            guard self.socket === socket else { break }
            guard let frame = try? JSONDecoder().decode(
                JSONObject.self,
                from: Data(text.utf8)
            ) else { continue }
            handle(frame)
        }
        guard self.socket === socket else { return }
        failPending(ConnectionError.transport("signalling_closed"))
        self.socket = nil
        socket.close()
        setStatus(.closed)
    }

    private func failPending(_ error: Error) {
        let mapped = error as? ConnectionError ?? ConnectionError.transport(error.localizedDescription)
        if let connect = connectWaiter {
            connectWaiter = nil
            connect.continuation.resume(throwing: mapped)
        } else if connectFailure == nil {
            connectFailure = mapped
        }
        let offer = offerWaiter
        offerWaiter = nil
        offerCandidates.removeAll()
        offer?.continuation.resume(throwing: mapped)
    }

    private func handle(_ frame: JSONObject) {
        if let kind = frame["t"]?.stringValue {
            switch kind {
            case "hello.ok":
                return
            case "peer.accepted":
                guard self.socket != nil else { return }
                connectFailure = nil
                setStatus(.connected)
                let waiter = connectWaiter
                connectWaiter = nil
                waiter?.continuation.resume()
                return
            case "peer.rejected":
                setStatus(.unauthorized)
                recordConnectFailure(ConnectionError.unauthorized)
                return
            case "peer.retry":
                recordConnectFailure(ConnectionError.transport("peer_retry"))
                return
            default:
                return
            }
        }
        let type = frame["type"]?.stringValue ?? ""
        if type == "answer" {
            let answer = frame["sdp"]?.stringValue ?? ""
            var candidates = (frame["candidates"]?.arrayValue ?? []).compactMap(\.stringValue)
            if let waiter = offerWaiter {
                candidates.append(contentsOf: offerCandidates)
                offerCandidates.removeAll()
                offerWaiter = nil
                if answer.isEmpty {
                    waiter.continuation.resume(throwing: ConnectionError.transport("empty_answer"))
                } else {
                    waiter.continuation.resume(returning: (answer, candidates))
                }
            } else {
                // A late duplicate answer is ignored; its candidates are still delivered.
                for candidate in candidates {
                    deliver(candidate: candidate)
                }
            }
            return
        }
        if type == "candidate", let line = Self.candidateLine(frame) {
            if offerWaiter != nil {
                offerCandidates.append(line)
            } else {
                deliver(candidate: line)
            }
        }
    }

    public func close() async {
        if let socket {
            invalidateSocket(socket)
        } else {
            receiveTask?.cancel()
            receiveTask = nil
        }
        failPending(ConnectionError.closed)
        setStatus(.closed)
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

    public func send(_ frame: ProtocolFrame) async throws {
        throw ConnectionError.notConnected
    }

    public func request(method: String, params: JSONObject, opId: String?) async throws -> JSONObject {
        guard let socket, currentStatus == .connected else {
            throw ConnectionError.notConnected
        }
        switch method {
        case "link.offer":
            let sdp = params["sdp"]?.stringValue ?? ""
            guard !sdp.isEmpty else {
                throw ProtocolRPCError(code: "invalid_params", message: "offer sdp is required")
            }
            let (answer, candidates) = try await offer(
                sdp: sdp,
                socket: socket,
                timeout: .seconds(20)
            )
            return [
                "answer_sdp": .string(answer),
                "candidates": .array(candidates.map { .string($0) }),
            ]
        case "link.candidate":
            let candidate = params["candidate"]?.stringValue ?? ""
            guard !candidate.isEmpty else {
                return ["ok": .bool(true)]
            }
            let frame: JSONObject = [
                "type": .string("candidate"),
                "candidate": .object(["candidate": .string(candidate)]),
            ]
            try await sendJSON(frame, socket: socket)
            return ["ok": .bool(true)]
        case "link.close":
            await close()
            return ["ok": .bool(true)]
        default:
            throw ProtocolRPCError(
                code: "method_not_found",
                message: "method not found: \(method)"
            )
        }
    }

    private func offer(
        sdp: String,
        socket: PairingSocket,
        timeout: Duration
    ) async throws -> (String, [String]) {
        let id = UUID()
        let timer = Task { [weak self] in
            try? await Task.sleep(for: timeout)
            await self?.timeoutOffer(id)
        }
        defer { timer.cancel() }
        if let previous = offerWaiter {
            offerWaiter = nil
            offerCandidates.removeAll()
            previous.continuation.resume(throwing: ConnectionError.transport("offer replaced"))
        }
        return try await withCheckedThrowingContinuation { continuation in
            offerWaiter = (id, continuation)
            offerCandidates = []
            Task { [weak self] in
                do {
                    try await self?.sendJSON(
                        ["type": .string("offer"), "sdp": .string(sdp)],
                        socket: socket
                    )
                } catch {
                    await self?.failOffer(id, error: ConnectionError.transport("signalling_failed"))
                }
            }
        }
    }

    private func timeoutOffer(_ id: UUID) {
        guard let waiter = offerWaiter, waiter.id == id else { return }
        offerWaiter = nil
        offerCandidates.removeAll()
        waiter.continuation.resume(throwing: ConnectionError.timeout)
    }

    private func failOffer(_ id: UUID, error: Error) {
        guard let waiter = offerWaiter, waiter.id == id else { return }
        offerWaiter = nil
        offerCandidates.removeAll()
        waiter.continuation.resume(throwing: error)
    }

    private func sendJSON(_ object: JSONObject, socket: PairingSocket) async throws {
        try await socket.send(try DirectWebSocketPairingClient.encode(object))
    }

    private static func candidateLine(_ frame: JSONObject) -> String? {
        if let raw = frame["candidate"]?.objectValue {
            return raw["candidate"]?.stringValue
        }
        if let raw = frame["candidate"]?.stringValue {
            return raw
        }
        return nil
    }
}

private final class RelayRedirectBlocker: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

private final class RelayFetchRace: @unchecked Sendable {
    private let lock = NSLock()
    private var continuation: CheckedContinuation<RelayTurnResponse, Error>?
    private var result: Result<RelayTurnResponse, Error>?
    private var tasks: [Task<Void, Never>] = []

    func install(_ continuation: CheckedContinuation<RelayTurnResponse, Error>) {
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

    func finish(_ result: Result<RelayTurnResponse, Error>) {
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

public enum RemoteConnectionFactoryError: Error, Equatable, Sendable {
    case noAddress
    case missingKey
}

public enum RemoteConnectionFactory {
    static let directHandshakeTimeout: Duration = .seconds(10)
    /// Covers socket open (8 s) + peer.accepted (15 s) + TURN fetch (8 s) + allocation
    /// (capped at 8 s, so a stalled allocation left room for a retry with fresh credentials)
    /// plus the WebRTC offer/answer and handshake within one overall attempt deadline.
    static let edgeHandshakeTimeout: Duration = .seconds(60)

    /// Build the production connection for a paired remote profile: direct first, edge when
    /// the direct socket never opened, with the Keychain device key and the pinned host key.
    public static func makeConnection(
        profile: RemoteHostProfile,
        keyStore: DeviceKeyStore = DeviceKeyStore()
    ) throws -> any Connection {
        if let error = profile.validationError {
            throw error
        }
        guard let hostPublicKey = try? Base64URL.decode(profile.hostPubkey) else {
            throw RemoteConnectionFactoryError.missingKey
        }
        guard let signingKey = try keyStore.loadSigningKey(for: profile.hostID) else {
            throw RemoteConnectionFactoryError.missingKey
        }
        let signer = try KeychainHandshakeSigner(
            signingKey: signingKey,
            hostPublicKey: hostPublicKey
        )
        var directConnection: LinkConnection?
        if let directURL = profile.resolvedDirectURL {
            let origin = DirectWebSocketPairingClient.origin(of: directURL)
            let auth = DeviceAuthConfiguration(
                deviceID: profile.deviceID,
                expectedHostID: profile.hostID,
                hostPublicKey: hostPublicKey,
                hostFingerprint: profile.hostPubkeyFp,
                deviceKey: signingKey,
                origin: origin
            )
            let signaling = WebSocketConnection(
                url: directURL,
                tokenProvider: { "" },
                client: "apple-ios",
                device: profile.deviceID,
                caps: ["files"],
                deviceAuth: auth
            )
            directConnection = LinkConnection(
                signaling: signaling,
                ownsSignaling: true,
                clientName: "apple-ios",
                caps: ["files"],
                signer: signer,
                handshakeTimeout: directHandshakeTimeout
            )
        }
        var edgeConnection: LinkConnection?
        if profile.resolvedEdgeURL != nil {
            let signaling = EdgePeerSignallingConnection(
                profile: profile,
                signingKey: signingKey,
                hostPublicKey: hostPublicKey
            )
            edgeConnection = LinkConnection(
                signaling: signaling,
                ownsSignaling: true,
                clientName: "apple-ios",
                caps: ["files"],
                signer: signer,
                handshakeTimeout: edgeHandshakeTimeout
            )
        }
        switch (directConnection, edgeConnection) {
        case (let direct?, let edge?):
            return FallbackConnection(
                primary: direct,
                fallback: edge,
                retryBaseMillis: 1_000,
                retryMaxMillis: 30_000,
                standbyEventLimit: 128
            )
        case (let direct?, nil):
            return direct
        case (nil, let edge?):
            return edge
        case (nil, nil):
            throw RemoteConnectionFactoryError.noAddress
        }
    }
}

/// Foreground/background connection lifecycle (plan 0090 D3).
public protocol RemoteSessionController: Sendable {
    func resume() async throws
    func suspend() async
}

/// The app supplies a UIApplication background task; tests supply a recorder. The manager
/// begins it before the grace delay so iOS does not suspend the 30-second timer.
public protocol BackgroundExecutionProviding: Sendable {
    func beginBackgroundTask(expiration: @escaping @Sendable () -> Void) async -> Int?
    func endBackgroundTask(_ id: Int) async
}

public struct NoBackgroundExecution: BackgroundExecutionProviding {
    public init() {}
    public func beginBackgroundTask(expiration: @escaping @Sendable () -> Void) async -> Int? { nil }
    public func endBackgroundTask(_ id: Int) async {}
}

public actor RemoteLifecycleManager {
    private let profilesProvider: @Sendable () async -> [RemoteHostProfile]
    private let controllerFactory: @Sendable (RemoteHostProfile) -> any RemoteSessionController
    private let backgroundDelay: Duration
    private let backgroundExecution: any BackgroundExecutionProviding
    private let onForegroundJoin: (@Sendable () -> Void)?
    private var controllers: [String: any RemoteSessionController] = [:]
    private var backgroundTask: Task<Void, Never>?
    private var backgroundTaskID: Int?
    private var foregroundTask: Task<Void, Never>?
    private var foregroundID: UUID?
    private var generation = 0

    public init(
        profilesProvider: @escaping @Sendable () async -> [RemoteHostProfile],
        controllerFactory: @escaping @Sendable (RemoteHostProfile) -> any RemoteSessionController,
        backgroundDelay: Duration = .seconds(30),
        backgroundExecution: any BackgroundExecutionProviding = NoBackgroundExecution(),
        onForegroundJoin: (@Sendable () -> Void)? = nil
    ) {
        self.profilesProvider = profilesProvider
        self.controllerFactory = controllerFactory
        self.backgroundDelay = backgroundDelay
        self.backgroundExecution = backgroundExecution
        self.onForegroundJoin = onForegroundJoin
    }

    /// Foreground: connect to every profile concurrently (render from GRDB, then `sync.since`).
    /// Bootstrap and a scenePhase `.active` event can call this together; callers share one run.
    public func enterForeground() async {
        await cancelBackground()
        if let existing = foregroundTask {
            // Coalesce with the in-flight run; bumping generation here would make its
            // child resume tasks skip resuming the hosts.
            onForegroundJoin?()
            await existing.value
            return
        }
        generation += 1
        let current = generation
        let id = UUID()
        foregroundID = id
        let task = Task { [weak self] in
            guard let self else { return }
            let profiles = await self.profilesProvider()
            await self.resumeAll(profiles, generation: current)
        }
        foregroundTask = task
        await task.value
        if foregroundID == id {
            foregroundTask = nil
            foregroundID = nil
        }
    }

    /// Resume one profile (used when opening a host) through the same controller table.
    public func resume(_ profile: RemoteHostProfile) async {
        let controller = controller(for: profile)
        try? await controller.resume()
    }

    /// Drop a cached controller after re-pairing so the next resume uses the new profile.
    public func forget(hostID: String) {
        controllers.removeValue(forKey: hostID)
    }

    private func controller(for profile: RemoteHostProfile) -> any RemoteSessionController {
        if let existing = controllers[profile.hostID] {
            return existing
        }
        let created = controllerFactory(profile)
        controllers[profile.hostID] = created
        return created
    }

    private func resumeAll(_ profiles: [RemoteHostProfile], generation expected: Int) async {
        await withTaskGroup(of: Void.self) { group in
            for profile in profiles {
                let controller = controller(for: profile)
                let manager = self
                group.addTask {
                    if await manager.isCurrent(expected) {
                        try? await controller.resume()
                    }
                }
            }
            await group.waitForAll()
        }
    }

    private func isCurrent(_ expected: Int) -> Bool {
        generation == expected
    }

    /// Background: keep a UIApplication background task alive for the grace delay, then
    /// disconnect only if no foreground transition has superseded this generation.
    public func enterBackground() async {
        generation += 1
        let current = generation
        foregroundTask?.cancel()
        foregroundTask = nil
        foregroundID = nil
        backgroundTask?.cancel()
        if let previous = backgroundTaskID {
            backgroundTaskID = nil
            await backgroundExecution.endBackgroundTask(previous)
        }
        let delay = backgroundDelay
        let expiration: @Sendable () -> Void = { [weak self] in
            Task { await self?.backgroundExpired(current) }
        }
        let taskID = await backgroundExecution.beginBackgroundTask(expiration: expiration)
        backgroundTaskID = taskID
        backgroundTask = Task { [weak self] in
            do {
                try await Task.sleep(for: delay)
            } catch {
                return
            }
            guard let self else { return }
            await self.disconnectIfCurrent(current)
        }
    }

    private func cancelBackground() async {
        backgroundTask?.cancel()
        backgroundTask = nil
        if let id = backgroundTaskID {
            backgroundTaskID = nil
            await backgroundExecution.endBackgroundTask(id)
        }
    }

    private func backgroundExpired(_ expected: Int) async {
        guard generation == expected else { return }
        backgroundTask?.cancel()
        backgroundTask = nil
        await disconnectIfCurrent(expected)
    }

    private func disconnectIfCurrent(_ expected: Int) async {
        guard generation == expected else { return }
        for controller in controllers.values {
            await controller.suspend()
        }
        if let id = backgroundTaskID {
            backgroundTaskID = nil
            await backgroundExecution.endBackgroundTask(id)
        }
    }

    /// Wait for a pending background disconnect (used by tests and background transitions).
    public func waitForBackgroundDisconnect() async {
        let task = backgroundTask
        await task?.value
    }
}

/// `BGAppRefreshTask` work: a short `sync.since` for the active host only, at most every 15 min.
public struct BackgroundRefreshRunner: Sendable {
    public typealias Sync = @Sendable (RemoteHostProfile, Int) async throws -> Int

    public let minimumInterval: TimeInterval
    private let sync: Sync

    public init(
        minimumInterval: TimeInterval = 15 * 60,
        sync: @escaping Sync
    ) {
        self.minimumInterval = minimumInterval
        self.sync = sync
    }

    public static let identifier = "bot.sevn.app.refresh"

    public func shouldRun(lastRun: Date?, now: Date = Date()) -> Bool {
        guard let lastRun else { return true }
        return now.timeIntervalSince(lastRun) >= minimumInterval
    }

    @discardableResult
    public func run(
        profiles: [RemoteHostProfile],
        activeHostID: String,
        lastSeq: Int,
        lastRun: Date? = nil,
        now: Date = Date()
    ) async throws -> Bool {
        guard shouldRun(lastRun: lastRun, now: now) else { return false }
        guard let profile = profiles.first(where: { $0.hostID == activeHostID }) else {
            return false
        }
        _ = try await sync(profile, lastSeq)
        return true
    }
}
