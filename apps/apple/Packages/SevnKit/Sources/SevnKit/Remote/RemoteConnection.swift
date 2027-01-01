import Foundation
import SevnContracts

/// Edge peer signalling transport for the sevn-link client (plan 0090 D2, plan 0080 D4).
///
/// Authenticates with the paired device key (`sevn-v1|peer|...`), waits for the host's
/// acceptance, then relays the WebRTC offer/answer/candidate frames over the edge peer socket.
public actor EdgePeerSignallingConnection: Connection {
    private let profile: RemoteHostProfile
    private let signingKey: DeviceSigningKey
    private let hostPublicKey: Data
    private var socket: PairingSocket?
    private var currentStatus: ConnectionStatus = .idle
    private var observers: [UUID: AsyncStream<ConnectionUpdate>.Continuation] = [:]
    private var lastSeqValue = 0

    public init(
        profile: RemoteHostProfile,
        signingKey: DeviceSigningKey,
        hostPublicKey: Data
    ) {
        self.profile = profile
        self.signingKey = signingKey
        self.hostPublicKey = hostPublicKey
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
        setStatus(.connecting)
        let url = try EdgeWebSocketPairingClient.peerURL(edgeURL: edgeURL, hostID: profile.hostID)
        let socket = PairingSocket(url: url)
        self.socket = socket
        guard await socket.waitOpen(timeout: .seconds(8)) else {
            setStatus(.closed)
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
        guard let signature = try? signingKey.sign(message) else {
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
            setStatus(.closed)
            throw ConnectionError.transport("signalling_failed")
        }
        let deadline = ContinuousClock.now + .seconds(15)
        while ContinuousClock.now < deadline {
            guard let text = await socket.receive(timeout: .seconds(15)) else {
                break
            }
            guard let frame = try? JSONDecoder().decode(JSONObject.self, from: Data(text.utf8)),
                  let kind = frame["t"]?.stringValue else {
                continue
            }
            switch kind {
            case "hello.ok":
                continue
            case "peer.accepted":
                setStatus(.connected)
                return
            case "peer.rejected":
                setStatus(.unauthorized)
                throw ConnectionError.unauthorized
            case "peer.retry":
                setStatus(.closed)
                throw ConnectionError.transport("peer_retry")
            default:
                continue
            }
        }
        setStatus(.closed)
        throw ConnectionError.timeout
    }

    public func close() async {
        socket?.close()
        socket = nil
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
            try await sendJSON(["type": .string("offer"), "sdp": .string(sdp)], socket: socket)
            var candidates: [JSONValue] = []
            let deadline = ContinuousClock.now + .seconds(20)
            while ContinuousClock.now < deadline {
                guard let text = await socket.receive(timeout: .seconds(20)) else { break }
                guard let frame = try? JSONDecoder().decode(JSONObject.self, from: Data(text.utf8))
                else { continue }
                let type = frame["type"]?.stringValue ?? ""
                if type == "answer", let answer = frame["sdp"]?.stringValue, !answer.isEmpty {
                    var accepted: [JSONValue] = []
                    while let extra = await socket.receive(timeout: .milliseconds(80)) {
                        if let candidateFrame = try? JSONDecoder().decode(
                            JSONObject.self, from: Data(extra.utf8)
                        ), candidateFrame["type"]?.stringValue == "candidate" {
                            if let line = Self.candidateLine(candidateFrame) {
                                accepted.append(.string(line))
                            }
                        } else {
                            break
                        }
                    }
                    candidates.append(contentsOf: accepted)
                    return [
                        "answer_sdp": .string(answer),
                        "candidates": .array(candidates),
                    ]
                }
                if type == "candidate", let line = Self.candidateLine(frame) {
                    candidates.append(.string(line))
                }
            }
            throw ConnectionError.timeout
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
            socket.close()
            return ["ok": .bool(true)]
        default:
            throw ProtocolRPCError(
                code: "method_not_found",
                message: "method not found: \(method)"
            )
        }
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

public final class RemoteHostSession: RemoteSessionController, @unchecked Sendable {
    private let profile: RemoteHostProfile
    private let eventLog: EventLog
    private let keyStore: DeviceKeyStore
    private let lock = NSLock()
    private var session: Session?
    private var connection: (any Connection)?

    public init(
        profile: RemoteHostProfile,
        eventLog: EventLog,
        keyStore: DeviceKeyStore = DeviceKeyStore()
    ) {
        self.profile = profile
        self.eventLog = eventLog
        self.keyStore = keyStore
    }

    public func resume() async throws {
        let connection = try RemoteConnectionFactory.makeConnection(
            profile: profile,
            keyStore: keyStore
        )
        lock.withLock { self.connection = connection }
        let session = await MainActor.run {
            let created = Session(
                connection: connection,
                eventLog: eventLog,
                hostName: profile.name
            )
            self.lock.withLock { self.session = created }
            return created
        }
        try await session.start()
    }

    public func suspend() async {
        let (current, connection) = lock.withLock {
            let current = session
            let connection = self.connection
            session = nil
            self.connection = nil
            return (current, connection)
        }
        if let current {
            await current.stop()
        }
        await connection?.close()
    }
}

public actor RemoteLifecycleManager {
    private let profilesProvider: @Sendable () async -> [RemoteHostProfile]
    private let controllerFactory: @Sendable (RemoteHostProfile) -> any RemoteSessionController
    private let backgroundDelay: Duration
    private var controllers: [String: any RemoteSessionController] = [:]
    private var backgroundTask: Task<Void, Never>?
    private var generation = 0

    public init(
        profilesProvider: @escaping @Sendable () async -> [RemoteHostProfile],
        controllerFactory: @escaping @Sendable (RemoteHostProfile) -> any RemoteSessionController,
        backgroundDelay: Duration = .seconds(30)
    ) {
        self.profilesProvider = profilesProvider
        self.controllerFactory = controllerFactory
        self.backgroundDelay = backgroundDelay
    }

    /// Foreground: connect to every profile (render from GRDB, then `sync.since`).
    public func enterForeground() async {
        generation += 1
        backgroundTask?.cancel()
        backgroundTask = nil
        let profiles = await profilesProvider()
        for profile in profiles {
            let controller: any RemoteSessionController
            if let existing = controllers[profile.hostID] {
                controller = existing
            } else {
                controller = controllerFactory(profile)
                controllers[profile.hostID] = controller
            }
            try? await controller.resume()
        }
    }

    /// Background: disconnect after 30 seconds and rely on push.
    public func enterBackground() {
        generation += 1
        let current = generation
        backgroundTask?.cancel()
        let delay = backgroundDelay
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

    private func disconnectIfCurrent(_ expected: Int) async {
        guard generation == expected else { return }
        for controller in controllers.values {
            await controller.suspend()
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
