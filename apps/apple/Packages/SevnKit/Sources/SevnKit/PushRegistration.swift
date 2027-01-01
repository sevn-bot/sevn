import CryptoKit
import Foundation
import SevnContracts

public enum PushEnvelopeError: Error, Equatable, Sendable, LocalizedError {
    case badEnvelope
    case expiredEnvelope
    case replayedEnvelope
    case missingKey

    public var errorDescription: String? {
        switch self {
        case .badEnvelope: return "bad envelope"
        case .expiredEnvelope: return "expired envelope"
        case .replayedEnvelope: return "replayed envelope"
        case .missingKey: return "missing device push key"
        }
    }
}

/// Envelope v1 (`0080 D7`): `{v, kid, ts, exp, n, ct}`.
public struct PushEnvelope: Codable, Equatable, Sendable {
    public let v: Int
    public let kid: String
    public let ts: Int
    public let exp: Int
    public let n: String
    public let ct: String

    public init(v: Int, kid: String, ts: Int, exp: Int, n: String, ct: String) {
        self.v = v
        self.kid = kid
        self.ts = ts
        self.exp = exp
        self.n = n
        self.ct = ct
    }

    public static func parse(jsonObject object: JSONObject) throws -> PushEnvelope {
        guard let rawVersion = object["v"], case .int(let v) = rawVersion, v == 1,
              let kid = object["kid"]?.stringValue, !kid.isEmpty,
              let rawTs = object["ts"], case .int(let ts) = rawTs,
              let rawExp = object["exp"], case .int(let exp) = rawExp,
              let n = object["n"]?.stringValue, !n.isEmpty,
              let ct = object["ct"]?.stringValue, !ct.isEmpty else {
            throw PushEnvelopeError.badEnvelope
        }
        guard exp > ts, exp <= ts + 3600,
              let nonce = try? Base64URL.decode(n), nonce.count == 24,
              let ctBytes = try? Base64URL.decode(ct), ctBytes.count >= 16 else {
            throw PushEnvelopeError.badEnvelope
        }
        return PushEnvelope(v: v, kid: kid, ts: ts, exp: exp, n: n, ct: ct)
    }

    public static func parse(any raw: Any) throws -> PushEnvelope {
        guard JSONSerialization.isValidJSONObject(raw),
              let data = try? JSONSerialization.data(withJSONObject: raw),
              let object = try? JSONDecoder().decode(JSONObject.self, from: data) else {
            throw PushEnvelopeError.badEnvelope
        }
        return try parse(jsonObject: object)
    }
}

public struct OpenedPushPayload: Codable, Equatable, Sendable {
    public let botID: String
    public let agentID: String
    public let title: String
    public let body: String
    public let seq: Int

    public init(
        botID: String,
        agentID: String,
        title: String,
        body: String,
        seq: Int
    ) {
        self.botID = botID
        self.agentID = agentID
        self.title = title
        self.body = body
        self.seq = seq
    }

    enum CodingKeys: String, CodingKey {
        case botID = "bot_id"
        case agentID = "agent_id"
        case title
        case body
        case seq
    }
}

public enum PushEnvelopeOpener {
    private static let futureSkew = 300

    /// Open and authenticate envelope v1 (pure reference decoder, mirrors `host push_keys`).
    public static func open(
        _ envelope: PushEnvelope,
        devicePrivateX25519: Data,
        hostPublicX25519: Data,
        kid: String,
        now: Int,
        lastTimestamp: Int = 0,
        seenNonces: inout Set<Data>
    ) throws -> (payload: OpenedPushPayload, ts: Int) {
        guard envelope.v == 1, envelope.kid == kid,
              devicePrivateX25519.count == 32, hostPublicX25519.count == 32 else {
            throw PushEnvelopeError.badEnvelope
        }
        guard envelope.exp > envelope.ts, envelope.exp <= envelope.ts + 3600 else {
            throw PushEnvelopeError.badEnvelope
        }
        guard let nonce = try? Base64URL.decode(envelope.n), nonce.count == 24,
              let ciphertext = try? Base64URL.decode(envelope.ct), ciphertext.count >= 16 else {
            throw PushEnvelopeError.badEnvelope
        }
        let material: Curve25519.KeyAgreement.PrivateKey
        let hostKey: Curve25519.KeyAgreement.PublicKey
        do {
            material = try Curve25519.KeyAgreement.PrivateKey(rawRepresentation: devicePrivateX25519)
            hostKey = try Curve25519.KeyAgreement.PublicKey(rawRepresentation: hostPublicX25519)
        } catch {
            throw PushEnvelopeError.badEnvelope
        }
        let shared: Data
        do {
            let secret = try material.sharedSecretFromKeyAgreement(with: hostKey)
            shared = secret.withUnsafeBytes { Data($0) }
        } catch {
            throw PushEnvelopeError.badEnvelope
        }
        guard let plaintext = NaclSecretBox.open(
            ciphertextAndTag: ciphertext,
            nonce: nonce,
            sharedSecret: shared
        ) else {
            throw PushEnvelopeError.badEnvelope
        }
        guard let decoded = try? JSONDecoder().decode(JSONObject.self, from: plaintext) else {
            throw PushEnvelopeError.badEnvelope
        }
        guard let meta = decoded["meta"]?.objectValue,
              let bodyObject = decoded["plaintext"]?.objectValue else {
            throw PushEnvelopeError.badEnvelope
        }
        guard meta["v"] == .int(1),
              meta["kid"]?.stringValue == kid,
              meta["kid"]?.stringValue == envelope.kid,
              case .int(let metaTs)? = meta["ts"], metaTs == envelope.ts,
              case .int(let metaExp)? = meta["exp"], metaExp == envelope.exp,
              meta["n"]?.stringValue == envelope.n else {
            throw PushEnvelopeError.badEnvelope
        }
        guard envelope.ts <= now + futureSkew else {
            throw PushEnvelopeError.badEnvelope
        }
        guard envelope.exp >= now else {
            throw PushEnvelopeError.expiredEnvelope
        }
        guard envelope.ts >= lastTimestamp else {
            throw PushEnvelopeError.replayedEnvelope
        }
        guard !seenNonces.contains(nonce) else {
            throw PushEnvelopeError.replayedEnvelope
        }
        guard let botID = bodyObject["bot_id"]?.stringValue, !botID.isEmpty,
              let agentID = bodyObject["agent_id"]?.stringValue, !agentID.isEmpty,
              let title = bodyObject["title"]?.stringValue,
              let body = bodyObject["body"]?.stringValue,
              case .int(let seq)? = bodyObject["seq"], seq >= 0 else {
            throw PushEnvelopeError.badEnvelope
        }
        guard botID.count <= 160, agentID.count <= 160,
              title.count <= 2000, body.count <= 20_000 else {
            throw PushEnvelopeError.badEnvelope
        }
        seenNonces.insert(nonce)
        return (
            OpenedPushPayload(
                botID: botID,
                agentID: agentID,
                title: title,
                body: body,
                seq: seq
            ),
            envelope.ts
        )
    }
}

/// Per-host replay state kept in the shared App Group defaults (D4).
public final class PushReplayStore: @unchecked Sendable {
    public struct HostState: Codable, Equatable, Sendable {
        public var lastTimestamp: Int
        public var nonces: [String]
    }

    private let defaults: UserDefaults
    private let key: String

    public init(
        defaults: UserDefaults = UserDefaults(suiteName: AppGroupProfileStore.appGroupIdentifier)
            ?? .standard,
        key: String = "sevn.push.replay.v1"
    ) {
        self.defaults = defaults
        self.key = key
    }

    public func load() -> [String: HostState] {
        guard let data = defaults.data(forKey: key),
              let states = try? JSONDecoder().decode([String: HostState].self, from: data) else {
            return [:]
        }
        return states
    }

    public func save(_ states: [String: HostState]) {
        if let data = try? JSONEncoder().encode(states) {
            defaults.set(data, forKey: key)
        }
    }

    public func state(for iterationKey: String) -> HostState {
        load()[iterationKey] ?? HostState(lastTimestamp: 0, nonces: [])
    }

    public func record(ts: Int, nonce: String, for iterationKey: String) {
        var states = load()
        var state = states[iterationKey] ?? HostState(lastTimestamp: 0, nonces: [])
        state.lastTimestamp = max(state.lastTimestamp, ts)
        state.nonces.append(nonce)
        if state.nonces.count > 64 {
            state.nonces.removeFirst(state.nonces.count - 64)
        }
        states[iterationKey] = state
        save(states)
    }

    public func reset() {
        defaults.removeObject(forKey: key)
    }
}

public enum NotificationContentBuilder {
    public struct Presentation: Equatable, Sendable {
        public let title: String
        public let body: String
        public let hostID: String?
        public let botID: String?
        public let agentID: String?
        public let isFallback: Bool
    }

    public static let fallback = Presentation(
        title: "sevn",
        body: "New message",
        hostID: nil,
        botID: nil,
        agentID: nil,
        isFallback: true
    )

    /// Apply an opened presentation to notification userInfo while stripping any
    /// identifiers that arrived in the raw push payload.
    public static func notificationUserInfo(
        base: [AnyHashable: Any],
        presentation: Presentation
    ) -> [AnyHashable: Any] {
        var info = base
        for key in ["host_id", "bot_id", "agent_id"] {
            info.removeValue(forKey: key)
        }
        info["sevn_fallback"] = presentation.isFallback ? "1" : "0"
        if !presentation.isFallback {
            info["host_id"] = presentation.hostID
            info["bot_id"] = presentation.botID
            info["agent_id"] = presentation.agentID
        }
        return info
    }

    private static let replayLock = NSLock()

    /// Build the notification content from the APNs userInfo. Any failure shows the generic
    /// text and never exposes the raw payload (plan 0090 D4).
    public static func prepare(
        userInfo: [AnyHashable: Any],
        keyStore: DeviceKeyStore,
        profileStore: AppGroupProfileStore,
        replayStore: PushReplayStore,
        now: Int = Int(Date().timeIntervalSince1970)
    ) -> Presentation {
        replayLock.withLock {
            prepareLocked(
                userInfo: userInfo,
                keyStore: keyStore,
                profileStore: profileStore,
                replayStore: replayStore,
                now: now
            )
        }
    }

    private static func prepareLocked(
        userInfo: [AnyHashable: Any],
        keyStore: DeviceKeyStore,
        profileStore: AppGroupProfileStore,
        replayStore: PushReplayStore,
        now: Int
    ) -> Presentation {
        guard let rawEnvelope = userInfo["sevn"] else {
            return fallback
        }
        guard let envelope = try? PushEnvelope.parse(any: rawEnvelope) else {
            return fallback
        }
        guard let profiles = try? profileStore.load() else {
            return fallback
        }
        let candidates = profiles.filter { $0.deviceID == envelope.kid }
        for profile in candidates {
            guard let hostPush = profile.hostPushPubkey,
                  let hostPub = try? Base64URL.decode(hostPush),
                  let material = try? keyStore.loadPushKey(for: profile.hostID) else {
                continue
            }
            let iterationKey = "\(profile.hostID)|\(profile.deviceID)"
            let state = replayStore.state(for: iterationKey)
            var seen = Set<Data>()
            for encoded in state.nonces {
                if let data = try? Base64URL.decode(encoded) {
                    seen.insert(data)
                }
            }
            do {
                let opened = try PushEnvelopeOpener.open(
                    envelope,
                    devicePrivateX25519: material.rawRepresentation,
                    hostPublicX25519: hostPub,
                    kid: profile.deviceID,
                    now: now,
                    lastTimestamp: state.lastTimestamp,
                    seenNonces: &seen
                )
                replayStore.record(
                    ts: opened.ts,
                    nonce: envelope.n,
                    for: iterationKey
                )
                return Presentation(
                    title: opened.payload.title,
                    body: opened.payload.body,
                    hostID: profile.hostID,
                    botID: opened.payload.botID,
                    agentID: opened.payload.agentID,
                    isFallback: false
                )
            } catch {
                continue
            }
        }
        return fallback
    }
}

/// Register APNs alert tokens and Live Activity tokens with the host (plan 0090 D4, D5).
public struct PushRegistrar: Sendable {
    public let connection: any Connection

    public init(connection: any Connection) {
        self.connection = connection
    }

    public func registerAlertToken(
        _ token: String,
        x25519PublicKey: String,
        platform: String = "ios"
    ) async throws -> PushRegisterResult {
        let params: JSONObject = [
            "token": .string(token),
            "pubkey_x25519": .string(x25519PublicKey),
            "platform": .string(platform),
        ]
        let result = try await connection.request(method: "push.register", params: params, opId: nil)
        return try JSONValue.object(result).decode(as: PushRegisterResult.self)
    }

    public func registerActivityToken(
        deviceID: String,
        activityToken: String
    ) async throws -> PushRegisterActivityResult {
        let params = PushRegisterActivityParams(
            activity_token: activityToken,
            device_id: deviceID
        )
        let encoded = try JSONValue.encode(params)
        let result = try await connection.request(
            method: "push.register_activity",
            params: encoded.objectValue ?? [:],
            opId: nil
        )
        return try JSONValue.object(result).decode(as: PushRegisterActivityResult.self)
    }
}

/// One host's Live Activity state: non-sensitive fields only (D5, D25).
public struct LiveActivityState: Codable, Hashable, Sendable {
    public let runningCount: Int
    public let botName: String
    public let status: String

    public init(runningCount: Int, botName: String, status: String) {
        self.runningCount = runningCount
        self.botName = botName
        self.status = status
    }

    enum CodingKeys: String, CodingKey {
        case runningCount = "running_count"
        case botName = "bot_name"
        case status
    }

    public func validated() throws -> LiveActivityState {
        guard runningCount >= 0,
              !botName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              botName.count <= 80,
              !status.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              status.count <= 32 else {
            throw PushEnvelopeError.badEnvelope
        }
        return self
    }
}

public enum LiveActivityEvent: String, Codable, Equatable, Sendable {
    case start
    case update
    case end
}

public struct LiveActivityTransition: Equatable, Sendable {
    public let hostID: String
    public let event: LiveActivityEvent
    public let state: LiveActivityState

    public init(hostID: String, event: LiveActivityEvent, state: LiveActivityState) {
        self.hostID = hostID
        self.event = event
        self.state = state
    }
}

/// Drives one Live Activity per host while any agent is running (plan 0090 D5).
public struct LiveActivityCoordinator: Sendable {
    public let hostID: String
    public private(set) var active: LiveActivityState?

    public init(hostID: String, active: LiveActivityState? = nil) {
        self.hostID = hostID
        self.active = active
    }

    public mutating func agentsChanged(
        runningCount: Int,
        botName: String,
        status: String
    ) throws -> LiveActivityTransition? {
        let state = try LiveActivityState(
            runningCount: runningCount,
            botName: botName,
            status: status
        ).validated()
        if state.runningCount == 0 {
            guard active != nil else { return nil }
            active = nil
            return LiveActivityTransition(hostID: hostID, event: .end, state: state)
        }
        if active == nil {
            active = state
            return LiveActivityTransition(hostID: hostID, event: .start, state: state)
        }
        guard active != state else { return nil }
        active = state
        return LiveActivityTransition(hostID: hostID, event: .update, state: state)
    }

    public mutating func hostOffline() -> LiveActivityTransition? {
        guard let current = active else { return nil }
        active = nil
        let state = LiveActivityState(
            runningCount: 0,
            botName: current.botName,
            status: "offline"
        )
        return LiveActivityTransition(hostID: hostID, event: .end, state: state)
    }
}

/// Registers every new Live Activity push token with the host via `push.register_activity`.
public final class LiveActivityTokenRegistration: @unchecked Sendable {
    private let lock = NSLock()
    private var registered: [String: String] = [:]
    private let register: @Sendable (String, String) async throws -> Void

    public init(register: @escaping @Sendable (String, String) async throws -> Void) {
        self.register = register
    }

    public func registerToken(_ token: String, deviceID: String) async throws {
        let cleaned = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty, cleaned.count <= 512 else {
            throw PushEnvelopeError.badEnvelope
        }
        let previous = lock.withLock { registered[deviceID] }
        guard previous != cleaned else { return }
        try await register(deviceID, cleaned)
        lock.withLock { registered[deviceID] = cleaned }
    }

    public func registeredToken(for deviceID: String) -> String? {
        lock.lock()
        defer { lock.unlock() }
        return registered[deviceID]
    }

    public func forget(deviceID: String) {
        lock.withLock {
            _ = registered.removeValue(forKey: deviceID)
        }
    }
}
