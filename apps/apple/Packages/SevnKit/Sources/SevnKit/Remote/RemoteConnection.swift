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

public actor EdgePeerSignallingConnection: Connection, HostCandidateDelivering {
    private let profile: RemoteHostProfile
    private let signingKey: DeviceSigningKey
    private let hostPublicKey: Data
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
    }

    init(
        profile: RemoteHostProfile,
        signingKey: DeviceSigningKey,
        hostPublicKey: Data,
        onHelloSent: @escaping @Sendable () async -> Void
    ) {
        self.profile = profile
        self.signingKey = signingKey
        self.hostPublicKey = hostPublicKey
        self.onHelloSent = onHelloSent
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

    public func connect() async throws {
        guard currentStatus != .connected else { return }
        guard let edgeURL = profile.resolvedEdgeURL else {
            throw ConnectionError.configuration("edge profile has no edge URL")
        }
        connectFailure = nil
        setStatus(.connecting)
        let url = try EdgeWebSocketPairingClient.peerURL(edgeURL: edgeURL, hostID: profile.hostID)
        let socket = PairingSocket(url: url)
        self.socket = socket
        receiveTask = Task { [weak self, socket] in
            await self?.receiveLoop(socket)
        }
        guard await socket.waitOpen(timeout: .seconds(8)) else {
            await close()
            throw ConnectionError.transport("edge_unreachable")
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
            await close()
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
            await close()
            throw ConnectionError.transport("signalling_failed")
        }
        if let onHelloSent {
            await onHelloSent()
        }
        do {
            try await waitForAccepted(timeout: .seconds(15))
            setStatus(.connected)
        } catch {
            await close()
            throw error
        }
    }

    private func waitForAccepted(timeout: Duration) async throws {
        if currentStatus == .connected { return }
        if let failure = connectFailure {
            connectFailure = nil
            throw failure
        }
        let id = UUID()
        let timer = Task { [weak self] in
            try? await Task.sleep(for: timeout)
            await self?.timeoutConnect(id)
        }
        defer { timer.cancel() }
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
            connectWaiter = (id, continuation)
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
        waiter.continuation.resume(throwing: ConnectionError.timeout)
    }

    private func receiveLoop(_ socket: PairingSocket) async {
        while let text = await socket.receive() {
            guard let frame = try? JSONDecoder().decode(
                JSONObject.self,
                from: Data(text.utf8)
            ) else { continue }
            handle(frame)
        }
        failPending(ConnectionError.transport("signalling_closed"))
        guard self.socket === socket else { return }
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
        receiveTask?.cancel()
        receiveTask = nil
        socket?.close()
        socket = nil
        failPending(ConnectionError.closed)
        setStatus(.closed)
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

public enum RemoteConnectionFactoryError: Error, Equatable, Sendable {
    case noAddress
    case missingKey
}

public enum RemoteConnectionFactory {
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
                signer: signer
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
                signer: signer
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
        backgroundExecution: any BackgroundExecutionProviding = NoBackgroundExecution()
    ) {
        self.profilesProvider = profilesProvider
        self.controllerFactory = controllerFactory
        self.backgroundDelay = backgroundDelay
        self.backgroundExecution = backgroundExecution
    }

    /// Foreground: connect to every profile concurrently (render from GRDB, then `sync.since`).
    /// Bootstrap and a scenePhase `.active` event can call this together; callers share one run.
    public func enterForeground() async {
        await cancelBackground()
        if let existing = foregroundTask {
            // Coalesce with the in-flight run; bumping generation here would make its
            // child resume tasks skip resuming the hosts.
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
