import Foundation
import SevnContracts

public enum DirectPairingOutcome: Equatable, Sendable {
    case paired(PairingResult)
    case neverOpened
    case failed(String)
}

public protocol DirectPairingClient: Sendable {
    func pair(link: PairLink, hello: PairingHello) async throws -> DirectPairingOutcome
}

public protocol EdgePairingClient: Sendable {
    func pair(link: PairLink, hello: PairingHello, nonce: Data) async throws -> PairingResult
}

/// Pairs this device from a scanned QR or opened `sevn://pair` link (plan 0090 D2).
public final class DevicePairer: @unchecked Sendable {
    private let keyStore: DeviceKeyStore
    private let profileStore: AppGroupProfileStore
    private let direct: any DirectPairingClient
    private let edge: any EdgePairingClient
    private let nonceGenerator: @Sendable () -> Data

    public init(
        keyStore: DeviceKeyStore = DeviceKeyStore(),
        profileStore: AppGroupProfileStore = AppGroupProfileStore(),
        direct: any DirectPairingClient = DirectWebSocketPairingClient(),
        edge: any EdgePairingClient = EdgeWebSocketPairingClient(),
        nonceGenerator: @escaping @Sendable () -> Data = DevicePairer.randomNonce
    ) {
        self.keyStore = keyStore
        self.profileStore = profileStore
        self.direct = direct
        self.edge = edge
        self.nonceGenerator = nonceGenerator
    }

    public static func randomNonce() -> Data {
        var generator = SystemRandomNumberGenerator()
        var bytes = [UInt8](repeating: 0, count: EdgePairingCrypto.nonceBytes)
        for index in bytes.indices {
            bytes[index] = UInt8.random(in: 0...255, using: &generator)
        }
        return Data(bytes)
    }

    public func pair(link: PairLink, deviceName: String) async throws -> RemoteHostProfile {
        let cleanedName = deviceName.trimmingCharacters(in: .whitespacesAndNewlines)
        let name = cleanedName.isEmpty ? "iPhone" : String(cleanedName.prefix(80))
        let signing = DeviceSigningKey()
        let push = DevicePushKey()
        let hello = PairingHello(
            ticket: link.ticket,
            devicePubkeyEd25519: signing.publicKeyBase64URL,
            devicePubkeyX25519: push.publicKeyBase64URL,
            deviceName: name,
            platform: "ios"
        )
        let result: PairingResult
        if let directURL = link.directURL {
            let outcome = try await direct.pair(link: link, hello: hello)
            switch outcome {
            case .paired(let paired):
                result = paired
            case .failed(let reason):
                throw DeviceIdentityError.pairingFailed(reason)
            case .neverOpened:
                guard link.edgeURL != nil else {
                    throw DeviceIdentityError.pairingFailed("the host did not answer")
                }
                result = try await edge.pair(
                    link: link,
                    hello: hello,
                    nonce: nonceGenerator()
                )
            }
        } else if link.edgeURL != nil {
            result = try await edge.pair(
                link: link,
                hello: hello,
                nonce: nonceGenerator()
            )
        } else {
            throw DeviceIdentityError.pairingFailed("the link has no host address")
        }
        try validate(result, against: link)
        if let existing = try profileStore.get(hostID: result.hostID),
           existing.hostPubkey != result.hostPubkey {
            throw DeviceIdentityError.hostIdentityChanged
        }
        let profile = RemoteHostProfile(
            hostID: result.hostID,
            name: link.directURL?.host ?? link.edgeURL?.host ?? result.hostID,
            hostPubkey: result.hostPubkey,
            hostPubkeyFp: result.hostFingerprint,
            deviceID: result.deviceID,
            scope: result.scope,
            directURL: link.directURL?.absoluteString,
            edgeURL: link.edgeURL?.absoluteString,
            hostPushPubkey: result.hostPushPubkey
        )
        try keyStore.saveKeys(signing: signing, push: push, for: result.hostID)
        try profileStore.upsert(profile)
        return profile
    }

    private func validate(_ result: PairingResult, against link: PairLink) throws {
        guard result.hostID == link.hostID, result.hostFingerprint == link.hostFingerprint else {
            throw DeviceIdentityError.hostIdentityChanged
        }
        try EdgePairingCrypto.validatePairedFields(result)
        guard DeviceScope(rawValue: result.scope.rawValue) != nil else {
            throw DeviceIdentityError.invalidPairing
        }
    }
}

// MARK: - Direct WebSocket pairing

public final class DirectWebSocketPairingClient: DirectPairingClient, @unchecked Sendable {
    private let connectTimeout: Duration
    private let replyTimeout: Duration

    public init(
        connectTimeout: Duration = .seconds(3),
        replyTimeout: Duration = .seconds(15)
    ) {
        self.connectTimeout = connectTimeout
        self.replyTimeout = replyTimeout
    }

    public func pair(link: PairLink, hello: PairingHello) async throws -> DirectPairingOutcome {
        guard let url = link.directURL else { return .neverOpened }
        let socket = PairingSocket(url: url)
        defer { socket.close() }
        let opened = await socket.waitOpen(timeout: connectTimeout)
        guard opened else { return .neverOpened }
        let origin = Self.origin(of: url)
        let helloFrame: JSONObject = [
            "t": .string("hello"),
            "proto": .array([.int(1), .int(1)]),
            "client": .string("ios"),
            "device": .string("dev_pairing"),
            "origin": .string(origin),
            "last_seq": .int(0),
            "caps": .array([]),
        ]
        let completeFrame: JSONObject = [
            "t": .string("pair.complete"),
            "ticket": .string(hello.ticket),
            "device_pubkey_ed25519": .string(hello.devicePubkeyEd25519),
            "device_pubkey_x25519": .string(hello.devicePubkeyX25519),
            "device_name": .string(hello.deviceName),
            "platform": .string(hello.platform),
        ]
        do {
            try await socket.send(try Self.encode(helloFrame))
            try await socket.send(try Self.encode(completeFrame))
            let deadline = ContinuousClock.now + replyTimeout
            while ContinuousClock.now < deadline {
                guard let text = await socket.receive(timeout: replyTimeout) else {
                    return .failed("pairing timed out: the host did not answer")
                }
                guard let frame = try? JSONDecoder().decode(
                    JSONObject.self, from: Data(text.utf8)
                ), let kind = frame["t"]?.stringValue else {
                    continue
                }
                if kind == "challenge" { continue }
                if kind == "welcome" {
                    return .failed("this device is already signed in locally")
                }
                if kind == "paired" {
                    guard let result = Self.pairedResult(from: frame),
                          result.hostID == link.hostID,
                          result.hostFingerprint == link.hostFingerprint else {
                        return .failed("the host sent a malformed or unexpected paired frame")
                    }
                    return .paired(result)
                }
                if kind == "error" {
                    return .failed(frame["message"]?.stringValue ?? "the host refused pairing")
                }
            }
            return .failed("pairing timed out: the host did not answer")
        } catch {
            return .failed("pairing failed: the connection closed")
        }
    }

    static func pairedResult(from frame: JSONObject) -> PairingResult? {
        guard let deviceID = frame["device_id"]?.stringValue, !deviceID.isEmpty,
              let hostID = frame["host_id"]?.stringValue, !hostID.isEmpty,
              let hostPubkey = frame["host_pubkey"]?.stringValue,
              let scopeText = frame["scope"]?.stringValue,
              let scope = DeviceScope(rawValue: scopeText),
              let raw = try? Base64URL.decode(hostPubkey), raw.count == 32 else {
            return nil
        }
        var push: String?
        if let value = frame["host_push_pubkey"]?.stringValue, !value.isEmpty {
            guard let data = try? Base64URL.decode(value), data.count == 32 else { return nil }
            push = value
        }
        return PairingResult(
            deviceID: deviceID,
            hostID: hostID,
            hostPubkey: hostPubkey,
            hostFingerprint: HandshakeVectorLayout.fingerprint(publicKey: raw),
            scope: scope,
            hostPushPubkey: push
        )
    }

    static func origin(of url: URL) -> String {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let scheme = components.scheme?.lowercased(),
              let host = components.host else {
            return url.absoluteString
        }
        var value = "\(scheme)://\(host)"
        if let port = components.port {
            let isDefault = (scheme == "http" && port == 80) || (scheme == "https" && port == 443)
                || (scheme == "ws" && port == 80) || (scheme == "wss" && port == 443)
            if !isDefault {
                value += ":\(port)"
            }
        }
        return value
    }

    static func encode(_ object: JSONObject) throws -> String {
        let data = try JSONEncoder().encode(JSONValue.object(object))
        return String(decoding: data, as: UTF8.self)
    }
}

/// The edge's base path, shared by pairing, signalling and TURN URLs.
enum EdgeURLPathPrefix {
    static func trimmed(from components: URLComponents) -> String {
        var path = components.percentEncodedPath
        while path.hasSuffix("/") {
            path.removeLast()
        }
        return path
    }
}

// MARK: - Edge WebSocket pairing

public final class EdgeWebSocketPairingClient: EdgePairingClient, @unchecked Sendable {
    private let timeout: Duration

    public init(timeout: Duration = .seconds(15)) {
        self.timeout = timeout
    }

    public static func peerURL(edgeURL: URL, hostID: String) throws -> URL {
        guard let components = URLComponents(url: edgeURL, resolvingAgainstBaseURL: false),
              let scheme = components.scheme?.lowercased(),
              let host = components.host else {
            throw DeviceIdentityError.invalidLink
        }
        let wsScheme: String
        switch scheme {
        case "https", "wss": wsScheme = "wss"
        case "http", "ws": wsScheme = "ws"
        default: throw DeviceIdentityError.invalidLink
        }
        var url = URLComponents()
        url.scheme = wsScheme
        url.host = host
        url.port = components.port
        url.percentEncodedPath = EdgeURLPathPrefix.trimmed(from: components)
            + "/v1/peer/\(hostID)"
        guard let built = url.url else { throw DeviceIdentityError.invalidLink }
        return built
    }

    public func pair(link: PairLink, hello: PairingHello, nonce: Data) async throws -> PairingResult {
        guard let edgeURL = link.edgeURL else {
            throw DeviceIdentityError.pairingFailed("edge pairing is not configured")
        }
        let fields: [String: String] = [
            "device_pubkey_ed25519": hello.devicePubkeyEd25519,
            "device_pubkey_x25519": hello.devicePubkeyX25519,
            "device_name": hello.deviceName,
            "platform": hello.platform,
        ]
        let (frame, session) = try EdgePairingCrypto.sealHello(
            ticket: hello.ticket,
            hostID: link.hostID,
            fields: fields,
            nonce: nonce
        )
        let socket = PairingSocket(url: try Self.peerURL(edgeURL: edgeURL, hostID: link.hostID))
        defer { socket.close() }
        guard await socket.waitOpen(timeout: timeout) else {
            throw DeviceIdentityError.pairingFailed("the edge did not answer")
        }
        do {
            try await socket.send(try DirectWebSocketPairingClient.encode(frame))
            let deadline = ContinuousClock.now + timeout
            while ContinuousClock.now < deadline {
                guard let text = await socket.receive(timeout: timeout) else {
                    throw DeviceIdentityError.pairingFailed("pairing timed out: the host did not answer")
                }
                guard let reply = try? JSONDecoder().decode(
                    JSONObject.self, from: Data(text.utf8)
                ) else {
                    continue
                }
                switch reply["t"]?.stringValue {
                case "pair.reject":
                    throw DeviceIdentityError.pairingFailed("the host refused this pairing link")
                case "pair.paired":
                    return try EdgePairingCrypto.openResponse(
                        frame: reply,
                        session: session,
                        expectedHostID: link.hostID,
                        expectedHostFingerprint: link.hostFingerprint
                    )
                default:
                    continue
                }
            }
            throw DeviceIdentityError.pairingFailed("pairing timed out: the host did not answer")
        } catch let error as DeviceIdentityError {
            throw error
        } catch {
            throw DeviceIdentityError.pairingFailed("the connection closed")
        }
    }
}

// MARK: - WebSocket helper

private final class OpenState: NSObject, URLSessionWebSocketDelegate, @unchecked Sendable {
    private let lock = NSLock()
    private var opened = false
    private var failed = false
    private var waiter: CheckedContinuation<Bool, Never>?

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didOpenWithProtocol protocol: String?
    ) {
        lock.lock()
        opened = true
        let cont = waiter
        waiter = nil
        lock.unlock()
        cont?.resume(returning: true)
    }

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
        reason: Data?
    ) {
        lock.lock()
        failed = true
        let cont = waiter
        waiter = nil
        lock.unlock()
        cont?.resume(returning: opened)
    }

    func markOpen() {
        lock.lock()
        opened = true
        let cont = waiter
        waiter = nil
        lock.unlock()
        cont?.resume(returning: true)
    }

    private func timeoutExpired() {
        let cont: CheckedContinuation<Bool, Never>? = lock.withLock {
            guard !opened, !failed else { return nil }
            failed = true
            let current = waiter
            waiter = nil
            return current
        }
        cont?.resume(returning: false)
    }

    func wait(timeout: Duration) async -> Bool {
        if Task.isCancelled { return false }
        let timeoutTask = Task { [weak self] in
            try? await Task.sleep(for: timeout)
            self?.timeoutExpired()
        }
        defer { timeoutTask.cancel() }
        return await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                let immediate: Bool? = lock.withLock {
                    if opened { return true }
                    if failed { return false }
                    if Task.isCancelled { return false }
                    waiter = continuation
                    return nil
                }
                if let immediate {
                    continuation.resume(returning: immediate)
                }
            }
        } onCancel: {
            self.timeoutExpired()
        }
    }

    func close() {
        lock.lock()
        let cont = waiter
        waiter = nil
        lock.unlock()
        cont?.resume(returning: opened)
    }
}

final class PairingReceiveState: @unchecked Sendable {
    private let lock = NSLock()
    private var queue: [String] = []
    private var waiters: [(id: UUID, continuation: CheckedContinuation<String?, Never>)] = []
    private var closed = false

    func install(_ id: UUID, _ continuation: CheckedContinuation<String?, Never>) {
        lock.lock()
        if !queue.isEmpty {
            let value = queue.removeFirst()
            lock.unlock()
            continuation.resume(returning: value)
            return
        }
        if closed {
            lock.unlock()
            continuation.resume(returning: nil)
            return
        }
        waiters.append((id, continuation))
        lock.unlock()
    }

    func enqueue(_ text: String) {
        let waiter: (id: UUID, continuation: CheckedContinuation<String?, Never>)?
        lock.lock()
        if closed {
            lock.unlock()
            return
        }
        if !waiters.isEmpty {
            waiter = waiters.removeFirst()
            lock.unlock()
            waiter?.continuation.resume(returning: text)
        } else {
            queue.append(text)
            lock.unlock()
        }
    }

    func timeout(_ id: UUID) {
        let continuation: CheckedContinuation<String?, Never>?
        lock.lock()
        if let index = waiters.firstIndex(where: { $0.id == id }) {
            continuation = waiters.remove(at: index).continuation
        } else {
            continuation = nil
        }
        lock.unlock()
        continuation?.resume(returning: nil)
    }

    /// The remote side ended the connection: deliver queued messages first, then nil.
    func finish() {
        lock.lock()
        closed = true
        let pending = waiters
        waiters.removeAll()
        lock.unlock()
        for waiter in pending {
            waiter.continuation.resume(returning: nil)
        }
    }

    /// Local close discards anything not yet delivered.
    func close() {
        lock.lock()
        closed = true
        let pending = waiters
        waiters.removeAll()
        queue.removeAll()
        lock.unlock()
        for waiter in pending {
            waiter.continuation.resume(returning: nil)
        }
    }
}

/// One WebSocket socket with one background receive loop. `receive(timeout:)` only waits on
/// the queue fed by that loop, so a timeout never cancels or races URLSession's receive, and
/// a frame that arrives after a timeout stays queued for the next call.
final class PairingSocket: @unchecked Sendable {
    private let state = OpenState()
    private let session: URLSession
    private let task: URLSessionWebSocketTask
    private let receiver = PairingReceiveState()
    private var receiveTask: Task<Void, Never>?

    init(url: URL) {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 15
        config.waitsForConnectivity = false
        let session = URLSession(configuration: config, delegate: state, delegateQueue: nil)
        let task = session.webSocketTask(with: url)
        self.session = session
        self.task = task
        task.maximumMessageSize = 256 * 1024
        task.resume()
        let receiver = self.receiver
        receiveTask = Task {
            while !Task.isCancelled {
                do {
                    switch try await task.receive() {
                    case .string(let text):
                        receiver.enqueue(text)
                    case .data(let data):
                        receiver.enqueue(String(decoding: data, as: UTF8.self))
                    @unknown default:
                        receiver.enqueue("")
                    }
                } catch {
                    receiver.finish()
                    return
                }
            }
        }
    }

    deinit {
        receiveTask?.cancel()
    }

    func waitOpen(timeout: Duration) async -> Bool {
        await state.wait(timeout: timeout)
    }

    func send(_ text: String) async throws {
        try await task.send(.string(text))
    }

    func receive(timeout: Duration? = nil) async -> String? {
        let id = UUID()
        let timer: Task<Void, Never>? = timeout.map { duration in
            Task { [receiver] in
                try? await Task.sleep(for: duration)
                receiver.timeout(id)
            }
        }
        defer { timer?.cancel() }
        return await withCheckedContinuation { continuation in
            receiver.install(id, continuation)
        }
    }

    func close() {
        receiveTask?.cancel()
        receiveTask = nil
        task.cancel(with: .normalClosure, reason: nil)
        session.invalidateAndCancel()
        state.close()
        receiver.close()
    }
}
