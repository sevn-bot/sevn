import Foundation
import SevnContracts
import SevnKit
import XCTest

private let handshakeVectorPath = "contracts/vectors/handshake_ws.json"
private let pairEdgeVectorPath = "contracts/vectors/pair_edge.json"

private func hex(_ data: Data) -> String {
    data.map { String(format: "%02x", $0) }.joined()
}

private func data(hex text: String) throws -> Data {
    var result = Data()
    var index = text.startIndex
    while index < text.endIndex {
        let next = text.index(index, offsetBy: 2, limitedBy: text.endIndex) ?? text.endIndex
        let pair = String(text[index..<next])
        guard let byte = UInt8(pair, radix: 16) else {
            throw NSError(domain: "tests", code: 1)
        }
        result.append(byte)
        index = next
    }
    return result
}

private struct HandshakeVectors: Decodable {
    struct Device: Decodable { let pubkey: String; let seed_hex: String }
    struct Host: Decodable { let pubkey: String; let pubkey_fp: String; let seed_hex: String }
    struct Case: Decodable {
        let name: String
        let nonce: String
        let origin: String
        let challenge_message_hex: String
        let auth_message_hex: String
        let host_sig: String
        let device_sig: String
    }
    let device: Device
    let host: Host
    let cases: [Case]
}

private struct PairEdgeVectors: Decodable {
    struct Host: Decodable { let pubkey_fp: String }
    struct Request: Decodable {
        let fields: [String: String]
        let hello: Hello
    }
    struct Hello: Decodable {
        let t: String
        let pair_id: String
        let nonce: String
        let ct: String
    }
    struct Response: Decodable {
        let ct: String
        let sig: String
    }
    let host_id: String
    let ticket: String
    let host: Host
    let nonce: String
    let pair_id: String
    let request: Request
    let response: Response
}

private func vectorData(_ relative: String) throws -> Data {
    let url = TestPaths.fixture(relative)
    if FileManager.default.fileExists(atPath: url.path) {
        return try Data(contentsOf: url)
    }
    throw NSError(
        domain: "RemoteTests",
        code: 2,
        userInfo: [NSLocalizedDescriptionKey: "missing vector \(relative) at \(url.path)"]
    )
}

private final class FakeDirectPairing: DirectPairingClient, @unchecked Sendable {
    var outcome: DirectPairingOutcome
    private(set) var helos: [PairingHello] = []
    private let lock = NSLock()

    init(_ outcome: DirectPairingOutcome) {
        self.outcome = outcome
    }

    func pair(link: PairLink, hello: PairingHello) async throws -> DirectPairingOutcome {
        lock.withLock {
            helos.append(hello)
        }
        return lock.withLock { outcome }
    }

    var callCount: Int {
        lock.withLock { helos.count }
    }
}

private final class FakeEdgePairing: EdgePairingClient, @unchecked Sendable {
    var result: PairingResult
    var error: Error?
    private(set) var nonces: [Data] = []
    private(set) var calls = 0
    private let lock = NSLock()

    init(result: PairingResult) {
        self.result = result
    }

    func pair(link: PairLink, hello: PairingHello, nonce: Data) async throws -> PairingResult {
        let (error, result): (Error?, PairingResult) = lock.withLock {
            calls += 1
            nonces.append(nonce)
            return (self.error, self.result)
        }
        if let error { throw error }
        return result
    }
}

private final class LoggingController: RemoteSessionController, @unchecked Sendable {
    let hostID: String
    private let lock = NSLock()
    private var events: [String] = []
    private var syncedSeq: Int?
    private let log: EventLog?
    private let connection: FakeConnection?

    init(hostID: String, log: EventLog? = nil, connection: FakeConnection? = nil) {
        self.hostID = hostID
        self.log = log
        self.connection = connection
    }

    func resume() async throws {
        let seq = try log?.lastSeq() ?? 0
        if let log, let connection {
            let calls = Calls(connection: connection)
            _ = try? await calls.syncSince(seq: seq)
            _ = log
        }
        lock.withLock {
            events.append("resume")
            syncedSeq = seq
        }
    }

    func suspend() async {
        lock.withLock {
            events.append("suspend")
        }
    }

    var recordedEvents: [String] {
        lock.withLock { events }
    }

    var lastSyncedSeq: Int? {
        lock.withLock { syncedSeq }
    }
}

private final class SyncRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var calls: [(String, Int)] = []

    func record(_ hostID: String, _ seq: Int) {
        lock.withLock {
            calls.append((hostID, seq))
        }
    }

    var recorded: [(String, Int)] {
        lock.withLock { calls }
    }
}

final class RemoteTests: XCTestCase {
    private func makeKeyStore() -> DeviceKeyStore {
        DeviceKeyStore(
            service: "bot.sevn.tests.remote.\(UUID().uuidString)",
            accessGroup: nil
        )
    }

    private func makePairStore() -> (AppGroupProfileStore, URL) {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-profiles-\(UUID().uuidString)", isDirectory: true)
        return (AppGroupProfileStore(directory: directory), directory)
    }

    private func makeResult(hostKey: DeviceSigningKey, hostID: String = "host_test") -> PairingResult {
        PairingResult(
            deviceID: "dev_123",
            hostID: hostID,
            hostPubkey: hostKey.publicKeyBase64URL,
            hostFingerprint: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            scope: .member,
            hostPushPubkey: DevicePushKey().publicKeyBase64URL
        )
    }

    func testDeviceKeyPerHostInKeychain() throws {
        try redGate("W2")
        let store = makeKeyStore()
        defer { store.deleteAllKeys() }
        let keyA = try store.signingKey(for: "host_a")
        let keyB = try store.signingKey(for: "host_b")
        XCTAssertNotEqual(keyA.rawPublicKey, keyB.rawPublicKey)
        XCTAssertEqual(keyA.rawPublicKey.count, 32)
        XCTAssertEqual(keyA.publicKeyBase64URL, Base64URL.encode(keyA.rawPublicKey))
        // A separate reader sees the same persisted key from the Keychain.
        let reread = DeviceKeyStore(service: store.service, accessGroup: nil)
        XCTAssertEqual(try reread.signingKey(for: "host_a").rawPublicKey, keyA.rawPublicKey)
        XCTAssertEqual(try reread.pushKey(for: "host_a").rawPublicKey.count, 32)
        store.deleteKeys(for: "host_a")
        XCTAssertNil(try reread.loadSigningKey(for: "host_a"))
        XCTAssertNotNil(try reread.loadSigningKey(for: "host_b"))
        XCTAssertEqual(reread.hostIDsWithKeys(), ["host_b"])
    }

    func testX25519KeyIsIndependentOfSigningKey() throws {
        try redGate("W2")
        let store = makeKeyStore()
        defer { store.deleteAllKeys() }
        let signing = try store.signingKey(for: "host_x")
        let push = try store.pushKey(for: "host_x")
        XCTAssertNotEqual(signing.rawPublicKey, push.rawPublicKey)
        let regeneratedSigning = try store.regenerateSigningKey(for: "host_x")
        XCTAssertNotEqual(regeneratedSigning.rawPublicKey, signing.rawPublicKey)
        XCTAssertEqual(try store.pushKey(for: "host_x").rawPublicKey, push.rawPublicKey)
        let regeneratedPush = try store.regeneratePushKey(for: "host_x")
        XCTAssertNotEqual(regeneratedPush.rawPublicKey, push.rawPublicKey)
        XCTAssertEqual(
            try store.signingKey(for: "host_x").rawPublicKey,
            regeneratedSigning.rawPublicKey
        )
    }

    func testPairingFromQRStoresProfileInAppGroup() async throws {
        try redGate("W2")
        let (profileStore, directory) = makePairStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let keyStore = makeKeyStore()
        defer { keyStore.deleteAllKeys() }
        let hostKey = DeviceSigningKey()
        let result = makeResult(hostKey: hostKey)
        let link = try PairLink.parse(
            "sevn://pair?h=\(result.hostID)&k=\(result.hostFingerprint)&t=ticket-123&d=wss%3A%2F%2Fmac.tailnet.ts.net%2Fws&e=https%3A%2F%2Fedge.example"
        )
        let direct = FakeDirectPairing(.paired(result))
        let edge = FakeEdgePairing(result: result)
        let pairer = DevicePairer(
            keyStore: keyStore,
            profileStore: profileStore,
            direct: direct,
            edge: edge
        )
        let profile = try await pairer.pair(link: link, deviceName: "Kitchen phone")
        XCTAssertEqual(profile.hostID, result.hostID)
        XCTAssertEqual(profile.hostPubkeyFp, result.hostFingerprint)
        XCTAssertEqual(profile.deviceID, result.deviceID)
        XCTAssertEqual(profile.scope, .member)
        XCTAssertEqual(profile.directURL, "wss://mac.tailnet.ts.net/ws")
        XCTAssertEqual(profile.edgeURL, "https://edge.example")
        XCTAssertEqual(profile.name, "mac.tailnet.ts.net")
        XCTAssertEqual(edge.calls, 0)
        let stored = try profileStore.load()
        XCTAssertEqual(stored, [profile])
        // Keys are in the Keychain for the paired host.
        XCTAssertNotNil(try keyStore.loadSigningKey(for: result.hostID))
        XCTAssertNotNil(try keyStore.loadPushKey(for: result.hostID))
        // The saved profile lives under the App Group directory.
        XCTAssertTrue(FileManager.default.fileExists(atPath: profileStore.fileURL.path))
        XCTAssertEqual(profileStore.directory.lastPathComponent.isEmpty, false)
    }

    func testPairingFallsBackToEdgeOnlyWhenDirectNeverOpened() async throws {
        try redGate("W2")
        let (profileStore, directory) = makePairStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let keyStore = makeKeyStore()
        defer { keyStore.deleteAllKeys() }
        let hostKey = DeviceSigningKey()
        let result = makeResult(hostKey: hostKey, hostID: "host_edge")
        let link = try PairLink.parse(
            "sevn://pair?h=host_edge&k=\(result.hostFingerprint)&t=ticket-123&d=wss%3A%2F%2Fmac.example%2Fws&e=https%3A%2F%2Fedge.example"
        )
        let direct = FakeDirectPairing(.neverOpened)
        let edge = FakeEdgePairing(result: result)
        let pairer = DevicePairer(
            keyStore: keyStore,
            profileStore: profileStore,
            direct: direct,
            edge: edge
        )
        let profile = try await pairer.pair(link: link, deviceName: "Phone")
        XCTAssertEqual(profile.hostID, "host_edge")
        XCTAssertEqual(direct.callCount, 1)
        XCTAssertEqual(edge.calls, 1)
        XCTAssertEqual(edge.nonces.first?.count, 32)
        // A direct refusal does not silently spend the edge ticket.
        let (otherStore, otherDirectory) = makePairStore()
        defer { try? FileManager.default.removeItem(at: otherDirectory) }
        let refusedDirect = FakeDirectPairing(.failed("unauthorized"))
        let refusedEdge = FakeEdgePairing(result: result)
        let refusedPairer = DevicePairer(
            keyStore: makeKeyStore(),
            profileStore: otherStore,
            direct: refusedDirect,
            edge: refusedEdge
        )
        do {
            _ = try await refusedPairer.pair(link: link, deviceName: "Phone")
            XCTFail("expected pairing refusal")
        } catch {
            XCTAssertEqual(error as? DeviceIdentityError, .pairingFailed("unauthorized"))
        }
        XCTAssertEqual(refusedEdge.calls, 0)
    }

    func testReinstallWithoutProfileClearsStaleKeychain() throws {
        try redGate("W2")
        let keyStore = makeKeyStore()
        defer { keyStore.deleteAllKeys() }
        _ = try keyStore.signingKey(for: "host_stale")
        _ = try keyStore.pushKey(for: "host_stale")
        let (profileStore, directory) = makePairStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let removed = try IdentityReconciler.reconcile(profiles: profileStore, keyStore: keyStore)
        XCTAssertEqual(removed, ["host_stale"])
        XCTAssertNil(try keyStore.loadSigningKey(for: "host_stale"))
        XCTAssertNil(try keyStore.loadPushKey(for: "host_stale"))
        // With a profile, its keys stay and only other hosts are pruned.
        let hostKey = DeviceSigningKey()
        let result = makeResult(hostKey: hostKey, hostID: "host_keep")
        try profileStore.upsert(RemoteHostProfile(
            hostID: result.hostID,
            name: "Keep",
            hostPubkey: result.hostPubkey,
            hostPubkeyFp: result.hostFingerprint,
            deviceID: result.deviceID,
            scope: .member,
            directURL: "wss://mac.example/ws"
        ))
        _ = try keyStore.signingKey(for: "host_keep")
        _ = try keyStore.pushKey(for: "host_keep")
        _ = try keyStore.signingKey(for: "host_extra")
        let pruned = try IdentityReconciler.reconcile(profiles: profileStore, keyStore: keyStore)
        XCTAssertEqual(pruned, ["host_extra"])
        XCTAssertNotNil(try keyStore.loadSigningKey(for: "host_keep"))
    }

    func testHandshakeVectorsSwift() throws {
        try redGate("W2")
        let vectors = try JSONDecoder().decode(
            HandshakeVectors.self,
            from: vectorData(handshakeVectorPath)
        )
        let deviceSeed = try data(hex: vectors.device.seed_hex)
        let signing = try DeviceSigningKey(rawRepresentation: deviceSeed)
        XCTAssertEqual(Base64URL.encode(signing.rawPublicKey), vectors.device.pubkey)
        let hostPublic = try Base64URL.decode(vectors.host.pubkey)
        XCTAssertEqual(HandshakeVectorLayout.fingerprint(publicKey: hostPublic), vectors.host.pubkey_fp)
        let signer = try KeychainHandshakeSigner(signingKey: signing, hostPublicKey: hostPublic)
        for vector in vectors.cases {
            let nonce = try Base64URL.decode(vector.nonce)
            let challenge = HandshakeVectorLayout.challengeMessage(
                nonce: nonce,
                origin: vector.origin
            )
            XCTAssertEqual(hex(challenge), vector.challenge_message_hex, vector.name)
            let auth = HandshakeVectorLayout.authMessage(
                nonce: nonce,
                origin: vector.origin,
                hostFingerprint: vectors.host.pubkey_fp
            )
            XCTAssertEqual(hex(auth), vector.auth_message_hex, vector.name)
            let hostSignature = try Base64URL.decode(vector.host_sig)
            XCTAssertTrue(signer.verifyHost(payload: challenge, sig: hostSignature), vector.name)
            var tampered = challenge
            tampered[tampered.count - 1] ^= 0x01
            XCTAssertFalse(signer.verifyHost(payload: tampered, sig: hostSignature), vector.name)
            let deviceSignature = try signer.sign(payload: auth)
            XCTAssertEqual(Base64URL.encode(deviceSignature), vector.device_sig, vector.name)
        }
        // The DTLS fingerprint helper matches the vector layout.
        let cert = Data("sevn-test-vector-dtls-device-cert-01".utf8)
        let dtls = try JSONDecoder().decode(
            HandshakeVectorsDTLS.self,
            from: vectorData("contracts/vectors/handshake.json")
        )
        XCTAssertEqual(HandshakeVectorLayout.dtlsFingerprint(certificate: cert), dtls.device.dtls_fp)
        for item in dtls.cases {
            let nonce = try Base64URL.decode(item.nonce)
            let challenge = HandshakeVectorLayout.dtlsChallengeMessage(
                nonce: nonce,
                clientFingerprint: dtls.device.dtls_fp,
                hostFingerprint: dtls.host.dtls_fp
            )
            XCTAssertEqual(hex(challenge), item.challenge_message_hex, item.name)
            let auth = HandshakeVectorLayout.dtlsAuthMessage(
                nonce: nonce,
                hostFingerprint: dtls.host.dtls_fp,
                clientFingerprint: dtls.device.dtls_fp
            )
            XCTAssertEqual(hex(auth), item.auth_message_hex, item.name)
        }
        XCTAssertEqual(HandshakeVectorLayout.hostID(publicKey: hostPublic), "host_6giyhl5vrqjpbthvtlx5xf2va4")
    }

    func testHandshakeSignerMatchesVectors() throws {
        try redGate("W2")
        let vectors = try JSONDecoder().decode(
            HandshakeVectors.self,
            from: vectorData(handshakeVectorPath)
        )
        let site = "bot.sevn.tests.signers.\(UUID().uuidString)"
        let keyStore = DeviceKeyStore(service: site, accessGroup: nil)
        defer { keyStore.deleteAllKeys() }
        // Store the vector's device seed under the host id, then build the signer from the store.
        let seed = try data(hex: vectors.device.seed_hex)
        let deviceID = "host_vector"
        let signing = try DeviceSigningKey(rawRepresentation: seed)
        let push = DevicePushKey()
        try keyStore.saveKeys(signing: signing, push: push, for: deviceID)
        let hostPublic = try Base64URL.decode(vectors.host.pubkey)
        let signer = try KeychainHandshakeSigner(
            hostID: deviceID,
            hostPublicKey: hostPublic,
            keyStore: keyStore
        )
        for vector in vectors.cases {
            let nonce = try Base64URL.decode(vector.nonce)
            let challenge = HandshakeVectorLayout.challengeMessage(
                nonce: nonce,
                origin: vector.origin
            )
            let hostSig = try Base64URL.decode(vector.host_sig)
            XCTAssertTrue(signer.verifyHost(payload: challenge, sig: hostSig), vector.name)
            XCTAssertFalse(signer.verifyHost(payload: challenge, sig: Data(repeating: 0, count: 64)))
            let auth = HandshakeVectorLayout.authMessage(
                nonce: nonce,
                origin: vector.origin,
                hostFingerprint: vectors.host.pubkey_fp
            )
            XCTAssertEqual(Base64URL.encode(try signer.sign(payload: auth)), vector.device_sig)
        }
    }

    func testEdgePairingCryptoMatchesVector() throws {
        try redGate("W2")
        let vectors = try JSONDecoder().decode(
            PairEdgeVectors.self,
            from: vectorData(pairEdgeVectorPath)
        )
        let nonce = try Base64URL.decode(vectors.nonce)
        let (frame, session) = try EdgePairingCrypto.sealHello(
            ticket: vectors.ticket,
            hostID: vectors.host_id,
            fields: vectors.request.fields,
            nonce: nonce
        )
        XCTAssertEqual(frame["t"]?.stringValue, "pair.hello")
        XCTAssertEqual(frame["pair_id"]?.stringValue, vectors.pair_id)
        XCTAssertEqual(frame["nonce"]?.stringValue, vectors.request.hello.nonce)
        XCTAssertEqual(frame["ct"]?.stringValue, vectors.request.hello.ct)
        let reply: JSONObject = [
            "t": .string("pair.paired"),
            "ct": .string(vectors.response.ct),
            "sig": .string(vectors.response.sig),
        ]
        let result = try EdgePairingCrypto.openResponse(
            frame: reply,
            session: session,
            expectedHostID: vectors.host_id,
            expectedHostFingerprint: vectors.host.pubkey_fp
        )
        XCTAssertEqual(result.deviceID, "dev_vector_phone")
        XCTAssertEqual(result.hostID, vectors.host_id)
        XCTAssertEqual(result.hostPubkey, "OfISJBAuLUSzHZ-0G1ddCHlKYI7UtZXKSvcNTm5uKls")
        XCTAssertEqual(result.scope, .member)
        XCTAssertEqual(result.hostPushPubkey, "RPj5ga9qcZR15czVmNGh6-zdEo3H0iS3Btd3IsZgaG8")
        // Tampering with the signature or fingerprint fails closed.
        var badReply = reply
        var sigBytes = try Base64URL.decode(vectors.response.sig)
        sigBytes[0] ^= 0x01
        badReply["sig"] = .string(Base64URL.encode(sigBytes))
        XCTAssertThrowsError(try EdgePairingCrypto.openResponse(
            frame: badReply,
            session: session,
            expectedHostID: vectors.host_id,
            expectedHostFingerprint: vectors.host.pubkey_fp
        ))
        XCTAssertThrowsError(try EdgePairingCrypto.openResponse(
            frame: reply,
            session: session,
            expectedHostID: vectors.host_id,
            expectedHostFingerprint: "wrong"
        ))
    }

    func testPairLinkRejectsUntrustedFields() throws {
        try redGate("W2")
        let good = "sevn://pair?h=host_abc&k=fp&t=ticket&d=wss%3A%2F%2Fmac.example%2Fws"
        let link = try PairLink.parse(good)
        XCTAssertEqual(link.hostID, "host_abc")
        XCTAssertEqual(link.directURL?.absoluteString, "wss://mac.example/ws")
        XCTAssertNil(link.edgeURL)
        let bad: [String] = [
            "https://example.com/pair?h=a&k=b&t=c",
            "sevn://pair?h=a&k=b",
            "sevn://pair?h=&k=b&t=c",
            "sevn://pair?h=a&k=b&t=c&d=javascript%3Aalert(1)",
            "sevn://pair?h=a&k=b&t=c&e=file%3A%2F%2F%2Fetc%2Fpasswd",
            "sevn://pair?h=a&k=b&t=c&d=wss%3A%2F%2Fuser%3Apass%40mac.example%2Fws",
            "sevn://pair?h=a&k=b&t=c&x=1",
            "sevn://pair?h=a&h=b&k=c&t=d",
            "sevn://pair?h=a&k=b&t=c#fragment",
            "",
        ]
        for raw in bad {
            XCTAssertThrowsError(try PairLink.parse(raw), raw) { error in
                XCTAssertEqual(error as? DeviceIdentityError, .invalidLink)
            }
        }
    }

    func testBackgroundDisconnectAndForegroundSync() async throws {
        try redGate("W2")
        let profiles = [
            RemoteHostProfile(
                hostID: "host_a",
                name: "A",
                hostPubkey: DeviceSigningKey().publicKeyBase64URL,
                hostPubkeyFp: "fp",
                deviceID: "dev_a",
                scope: .member,
                directURL: "wss://a.example/ws"
            ),
            RemoteHostProfile(
                hostID: "host_b",
                name: "B",
                hostPubkey: DeviceSigningKey().publicKeyBase64URL,
                hostPubkeyFp: "fp",
                deviceID: "dev_b",
                scope: .member,
                directURL: "wss://b.example/ws"
            ),
        ]
        // Fix profile fingerprints so validation accepts them.
        let fixed = profiles.map { profile -> RemoteHostProfile in
            let raw = try! Base64URL.decode(profile.hostPubkey)
            var copy = profile
            copy.hostPubkeyFp = HandshakeVectorLayout.fingerprint(publicKey: raw)
            return copy
        }
        let lock = NSLock()
        let controllerBox = SyncRecorderBox<LoggingController>()
        let manager = RemoteLifecycleManager(
            profilesProvider: { fixed },
            controllerFactory: { profile in
                let controller = LoggingController(hostID: profile.hostID)
                controllerBox.set(profile.hostID, controller)
                return controller
            },
            backgroundDelay: .milliseconds(40)
        )
        await manager.enterForeground()
        let created = controllerBox.all()
        _ = lock
        XCTAssertEqual(created.count, 2)
        XCTAssertEqual(created["host_a"]?.recordedEvents, ["resume"])
        XCTAssertEqual(created["host_b"]?.recordedEvents, ["resume"])
        await manager.enterBackground()
        // Still connected before the 30 s (here 40 ms) grace period ends.
        XCTAssertEqual(created["host_a"]?.recordedEvents, ["resume"])
        await manager.waitForBackgroundDisconnect()
        XCTAssertEqual(created["host_a"]?.recordedEvents, ["resume", "suspend"])
        XCTAssertEqual(created["host_b"]?.recordedEvents, ["resume", "suspend"])
        await manager.enterForeground()
        XCTAssertEqual(created["host_a"]?.recordedEvents, ["resume", "suspend", "resume"])
        XCTAssertEqual(created["host_b"]?.recordedEvents, ["resume", "suspend", "resume"])

        // Foreground sync sends sync.since from the last GRDB seq, and a cancelled background
        // transition never disconnects a host that came back to the foreground.
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        try log.append(seq: 1, kind: "test", data: [:])
        try log.append(seq: 5, kind: "test", data: [:])
        let connection = FakeConnection(handler: { method, params in
            if method == "sync.since" {
                return encodedObject(SyncSinceResult(host_seq: 5, more: false, next_seq: 5))
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        })
        let syncController = LoggingController(
            hostID: "host_a",
            log: log,
            connection: connection
        )
        let syncManager = RemoteLifecycleManager(
            profilesProvider: { [fixed[0]] },
            controllerFactory: { _ in syncController },
            backgroundDelay: .milliseconds(30)
        )
        await syncManager.enterForeground()
        XCTAssertEqual(syncController.lastSyncedSeq, 5)
        await syncManager.enterBackground()
        await syncManager.enterForeground()
        await syncManager.waitForBackgroundDisconnect()
        XCTAssertEqual(syncController.recordedEvents, ["resume", "resume"])
    }

    func testBGRefreshSyncsActiveHost() async throws {
        try redGate("W2")
        let hostKey = DeviceSigningKey()
        let fingerprint = HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey)
        let profiles = ["host_a", "host_b"].map { hostID in
            RemoteHostProfile(
                hostID: hostID,
                name: hostID,
                hostPubkey: hostKey.publicKeyBase64URL,
                hostPubkeyFp: fingerprint,
                deviceID: "dev_\(hostID)",
                scope: .member,
                directURL: "wss://\(hostID).example/ws"
            )
        }
        let recorder = SyncRecorder()
        let runner = BackgroundRefreshRunner { profile, seq in
            recorder.record(profile.hostID, seq)
            return seq
        }
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        XCTAssertFalse(runner.shouldRun(lastRun: now.addingTimeInterval(-60), now: now))
        XCTAssertTrue(runner.shouldRun(lastRun: now.addingTimeInterval(-15 * 60 - 1), now: now))
        XCTAssertTrue(runner.shouldRun(lastRun: nil, now: now))
        let ran = try await runner.run(
            profiles: profiles,
            activeHostID: "host_b",
            lastSeq: 12,
            lastRun: nil,
            now: now
        )
        XCTAssertTrue(ran)
        XCTAssertEqual(recorder.recorded.count, 1)
        XCTAssertEqual(recorder.recorded.first?.0, "host_b")
        XCTAssertEqual(recorder.recorded.first?.1, 12)
        // Not due yet, and an unknown active host does nothing.
        let notDue = try await runner.run(
            profiles: profiles,
            activeHostID: "host_b",
            lastSeq: 12,
            lastRun: now.addingTimeInterval(-60),
            now: now
        )
        XCTAssertFalse(notDue)
        let missing = try await runner.run(
            profiles: profiles,
            activeHostID: "host_missing",
            lastSeq: 12,
            lastRun: nil,
            now: now
        )
        XCTAssertFalse(missing)
        XCTAssertEqual(recorder.recorded.count, 1)
    }
}

private struct HandshakeVectorsDTLS: Decodable {
    struct Device: Decodable { let dtls_fp: String }
    struct Host: Decodable { let dtls_fp: String }
    struct Case: Decodable {
        let name: String
        let nonce: String
        let challenge_message_hex: String
        let auth_message_hex: String
    }
    let device: Device
    let host: Host
    let cases: [Case]
}

private final class SyncRecorderBox<Value>: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [String: Value] = [:]

    func set(_ key: String, _ value: Value) {
        lock.withLock { values[key] = value }
    }

    func all() -> [String: Value] {
        lock.withLock { values }
    }
}
