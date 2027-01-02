import CryptoKit
#if os(macOS)
import Darwin
#endif
import Foundation
import SevnContracts
@testable import SevnKit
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
            accessGroup: nil,
            keychain: MemoryKeychain()
        )
    }

    private func makeRealKeyStore() -> DeviceKeyStore {
        DeviceKeyStore(
            service: "bot.sevn.tests.real.\(UUID().uuidString)",
            accessGroup: nil
        )
    }

    private func realKeychainOrSkip(_ body: () throws -> Void) throws {
        do {
            try body()
        } catch let DeviceIdentityError.keychain(status) where status == errSecInteractionNotAllowed {
            throw XCTSkip("Keychain interaction is not allowed (errSecInteractionNotAllowed, \(status)); skipping real-Keychain test")
        }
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
        let store = makeRealKeyStore()
        try realKeychainOrSkip {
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
    }

    func testX25519KeyIsIndependentOfSigningKey() throws {
        let store = makeRealKeyStore()
        try realKeychainOrSkip {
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
    }

    func testPairingFromQRStoresProfileInAppGroup() async throws {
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
            let deviceVerify = try Curve25519.Signing.PublicKey(rawRepresentation: signing.rawPublicKey)
            XCTAssertTrue(deviceVerify.isValidSignature(deviceSignature, for: auth), vector.name)
            XCTAssertTrue(
                deviceVerify.isValidSignature(try Base64URL.decode(vector.device_sig), for: auth),
                vector.name
            )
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
        let vectors = try JSONDecoder().decode(
            HandshakeVectors.self,
            from: vectorData(handshakeVectorPath)
        )
        let site = "bot.sevn.tests.signers.\(UUID().uuidString)"
        let keyStore = DeviceKeyStore(service: site, accessGroup: nil, keychain: MemoryKeychain())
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
            let signature = try signer.sign(payload: auth)
            let deviceVerify = try Curve25519.Signing.PublicKey(rawRepresentation: signer.devicePublicKey)
            XCTAssertTrue(deviceVerify.isValidSignature(signature, for: auth), vector.name)
            XCTAssertTrue(
                deviceVerify.isValidSignature(try Base64URL.decode(vector.device_sig), for: auth),
                vector.name
            )
        }
    }

    func testEdgePairingCryptoMatchesVector() throws {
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

    func testEdgeURLPathPrefixIsPreservedForPairingSignallingAndTurn() throws {
        let cases: [(edge: String, prefix: String)] = [
            ("https://edge.example", ""),
            ("https://edge.example/", ""),
            ("https://edge.example/sevn", "/sevn"),
            ("https://edge.example/sevn/", "/sevn"),
            ("https://edge.example/edge/sevn/", "/edge/sevn"),
            ("https://edge.example/my%20edge", "/my%20edge"),
            ("https://edge.example/my%20edge/", "/my%20edge"),
        ]
        for item in cases {
            let edgeURL = try XCTUnwrap(URL(string: item.edge), item.edge)
            let peerURL = try EdgeWebSocketPairingClient.peerURL(
                edgeURL: edgeURL,
                hostID: "host_prefix"
            )
            XCTAssertEqual(
                peerURL.absoluteString,
                "wss://edge.example\(item.prefix)/v1/peer/host_prefix",
                "pairing URL for \(item.edge)"
            )
            let request = try EdgePeerSignallingConnection.relayRequest(
                edgeURL: edgeURL,
                hostID: "host_prefix",
                deviceID: "dev_prefix"
            )
            XCTAssertEqual(
                request.url?.absoluteString,
                "https://edge.example\(item.prefix)/v1/turn",
                "TURN URL for \(item.edge)"
            )
            XCTAssertEqual(
                peerURL.absoluteString,
                "wss://edge.example\(item.prefix)/v1/peer/host_prefix",
                "peer URL and TURN URL must use the same prefix for \(item.edge)"
            )
        }
    }

    func testProfileSaveAndReloadKeepsEdgeURLPathPrefix() throws {
        let (store, directory) = makePairStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let hostKey = DeviceSigningKey()
        let rawEdgeURL = "https://edge.example/nested/sevn%20edge/"
        let profile = RemoteHostProfile(
            hostID: "host_edge_prefix",
            name: "Edge prefix",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge_prefix",
            scope: .member,
            edgeURL: rawEdgeURL
        )
        try store.save([profile])
        let loaded = try store.load()
        XCTAssertEqual(loaded, [profile])
        let edgeURL = try XCTUnwrap(loaded.first?.resolvedEdgeURL)
        XCTAssertEqual(edgeURL.absoluteString, rawEdgeURL)
        let peerURL = try EdgeWebSocketPairingClient.peerURL(
            edgeURL: edgeURL,
            hostID: profile.hostID
        )
        XCTAssertEqual(
            peerURL.absoluteString,
            "wss://edge.example/nested/sevn%20edge/v1/peer/host_edge_prefix"
        )
        let request = try EdgePeerSignallingConnection.relayRequest(
            edgeURL: edgeURL,
            hostID: profile.hostID,
            deviceID: profile.deviceID
        )
        XCTAssertEqual(
            request.url?.absoluteString,
            "https://edge.example/nested/sevn%20edge/v1/turn"
        )
    }

    private func nextPairingMessage(_ state: PairingReceiveState) async -> String? {
        await withCheckedContinuation { continuation in
            state.install(UUID(), continuation)
        }
    }

    func testPairingReceiveQueueDeliversAllQueuedMessagesBeforeRemoteEnd() async {
        let state = PairingReceiveState()
        state.enqueue("one")
        state.enqueue("two")
        state.enqueue("three")
        state.finish()
        let first = await nextPairingMessage(state)
        let second = await nextPairingMessage(state)
        let third = await nextPairingMessage(state)
        let end = await nextPairingMessage(state)
        XCTAssertEqual(first, "one")
        XCTAssertEqual(second, "two")
        XCTAssertEqual(third, "three")
        XCTAssertNil(end, "queued messages must be delivered before the end sentinel")
        let afterEnd = await nextPairingMessage(state)
        XCTAssertNil(afterEnd)
    }

    func testPairingReceiveQueueLocalCloseDiscardsQueuedMessages() async {
        let state = PairingReceiveState()
        state.enqueue("discarded")
        state.close()
        let value = await nextPairingMessage(state)
        XCTAssertNil(value, "local close must discard queued messages")
    }

    func testPairingReceiveQueueIgnoresMessagesEnqueuedAfterEnd() async {
        let state = PairingReceiveState()
        state.enqueue("kept")
        state.finish()
        state.enqueue("ignored")
        let first = await nextPairingMessage(state)
        let second = await nextPairingMessage(state)
        XCTAssertEqual(first, "kept")
        XCTAssertNil(second)
    }

    func testPairingReceiveQueueEndsPendingWaiterWithNil() async {
        let state = PairingReceiveState()
        let value = await withCheckedContinuation { (continuation: CheckedContinuation<String?, Never>) in
            state.install(UUID(), continuation)
            state.finish()
        }
        XCTAssertNil(value)
    }

    func testDirectPairingRefusalSurvivesImmediateClose() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            try:
                await ws.recv()
                await ws.recv()
                await ws.send(json.dumps({"t": "error", "message": "refused"}))
            finally:
                await ws.close()
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let link = try PairLink.parse(
            "sevn://pair?h=host_direct_refuse&k=fp&t=ticket&d=ws%3A%2F%2F127.0.0.1%3A\(server.port)%2Fws"
        )
        let hello = PairingHello(
            ticket: "ticket",
            devicePubkeyEd25519: "device-ed",
            devicePubkeyX25519: "device-x",
            deviceName: "Phone",
            platform: "ios"
        )
        let client = DirectWebSocketPairingClient(
            connectTimeout: .seconds(3),
            replyTimeout: .seconds(3)
        )
        for _ in 0..<10 {
            let outcome = try await client.pair(link: link, hello: hello)
            XCTAssertEqual(outcome, .failed("refused"))
        }
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testEdgePairingRefusalSurvivesImmediateClose() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            try:
                await ws.recv()
                await ws.send(json.dumps({"t": "pair.reject"}))
            finally:
                await ws.close()
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let link = try PairLink.parse(
            "sevn://pair?h=host_edge_refuse&k=fp&t=ticket&e=ws%3A%2F%2F127.0.0.1%3A\(server.port)"
        )
        let hello = PairingHello(
            ticket: "ticket",
            devicePubkeyEd25519: DeviceSigningKey().publicKeyBase64URL,
            devicePubkeyX25519: DevicePushKey().publicKeyBase64URL,
            deviceName: "Phone",
            platform: "ios"
        )
        let client = EdgeWebSocketPairingClient(timeout: .seconds(3))
        for _ in 0..<10 {
            do {
                _ = try await client.pair(link: link, hello: hello, nonce: Data(repeating: 7, count: 32))
                XCTFail("expected edge pairing refusal")
            } catch let error as DeviceIdentityError {
                XCTAssertEqual(error, .pairingFailed("the host refused this pairing link"))
            }
        }
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testEdgePeerRejectedAndRetrySurviveImmediateClose() async throws {
        #if os(macOS)
        func runCase(
            kind: String,
            expected: ConnectionError
        ) async throws {
            let server = try PythonWebSocketServer(script: """
            import asyncio, json, sys, websockets
            port = int(sys.argv[1])
            async def handler(ws):
                try:
                    await ws.recv()
                    await ws.send(json.dumps({"t": "hello.ok"}))
                    await ws.send(json.dumps({"t": "\(kind)"}))
                finally:
                    await ws.close()
            async def main():
                async with websockets.serve(handler, "127.0.0.1", port):
                    print("READY", flush=True)
                    await asyncio.Future()
            asyncio.run(main())
            """)
            defer { server.stop() }
            let hostKey = DeviceSigningKey()
            let profile = RemoteHostProfile(
                hostID: "host_edge_\(kind)",
                name: "Edge",
                hostPubkey: hostKey.publicKeyBase64URL,
                hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
                deviceID: "dev_edge_\(kind)",
                scope: .member,
                edgeURL: "ws://127.0.0.1:\(server.port)"
            )
            for _ in 0..<10 {
                let connection = EdgePeerSignallingConnection(
                    profile: profile,
                    signingKey: DeviceSigningKey(),
                    hostPublicKey: hostKey.rawPublicKey
                )
                defer { Task { await connection.close() } }
                do {
                    try await connection.connect(within: .seconds(2))
                    XCTFail("expected \(kind) to fail connect")
                } catch let error as ConnectionError {
                    XCTAssertEqual(error, expected, kind)
                }
                await connection.close()
            }
        }
        try await runCase(kind: "peer.rejected", expected: .unauthorized)
        try await runCase(kind: "peer.retry", expected: .transport("peer_retry"))
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testLifecycleManagerUsesBackgroundTaskAndCancelsOnForeground() async throws {
        let profile = RemoteHostProfile(
            hostID: "host_a",
            name: "A",
            hostPubkey: DeviceSigningKey().publicKeyBase64URL,
            hostPubkeyFp: "fp",
            deviceID: "dev_a",
            scope: .member,
            directURL: "wss://a.example/ws"
        )
        let controller = LoggingController(hostID: "host_a")
        let background = FakeBackgroundExecution()
        let manager = RemoteLifecycleManager(
            profilesProvider: { [profile] },
            controllerFactory: { _ in controller },
            backgroundDelay: .seconds(2),
            backgroundExecution: background
        )
        await manager.enterBackground()
        let began = await background.began
        XCTAssertEqual(began, 1, "the grace delay must run inside a background task")
        await manager.enterForeground()
        let ended = await background.ended
        XCTAssertFalse(ended.isEmpty, "foreground must end the background task")
        try? await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(controller.recordedEvents.contains("suspend"), false)
        await manager.enterBackground()
        await manager.waitForBackgroundDisconnect()
        XCTAssertEqual(controller.recordedEvents.last, "suspend")
        let endedAfter = await background.ended
        XCTAssertGreaterThanOrEqual(endedAfter.count, 2)
    }

    func testLifecycleManagerForgetDropsCachedController() async throws {
        let profile = RemoteHostProfile(
            hostID: "host_forget",
            name: "A",
            hostPubkey: DeviceSigningKey().publicKeyBase64URL,
            hostPubkeyFp: "fp",
            deviceID: "dev_a",
            scope: .member,
            directURL: "wss://a.example/ws"
        )
        let box = SyncRecorderBox<LoggingController>()
        let manager = RemoteLifecycleManager(
            profilesProvider: { [profile] },
            controllerFactory: { profile in
                let controller = LoggingController(hostID: profile.hostID)
                let key = String(box.all().count)
                box.set(key, controller)
                return controller
            }
        )
        await manager.enterForeground()
        let oldController = try XCTUnwrap(box.all()["0"])
        XCTAssertEqual(oldController.recordedEvents, ["resume"])
        await manager.forget(hostID: "host_forget")
        await manager.enterForeground()
        let controllers = box.all()
        XCTAssertEqual(controllers.count, 2, "forget must drop the cached controller")
        XCTAssertEqual(oldController.recordedEvents, ["resume"], "old controller is not resumed again")
        XCTAssertEqual(controllers["1"]?.recordedEvents, ["resume"])
    }

    func testPairingSocketTimeoutReturnsOnTimeAndKeepsLateMessage() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            await asyncio.sleep(1.2)
            await ws.send("late-message")
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let socket = PairingSocket(url: URL(string: "ws://127.0.0.1:\(server.port)/ws")!)
        defer { socket.close() }
        let opened = await socket.waitOpen(timeout: .seconds(3))
        XCTAssertTrue(opened)
        let clock = ContinuousClock()
        let start = clock.now
        let timedOut = await socket.receive(timeout: .milliseconds(200))
        let elapsed = clock.now - start
        XCTAssertNil(timedOut)
        XCTAssertLessThan(elapsed, .seconds(1), "timeout must return on time")
        let next = await socket.receive(timeout: .seconds(3))
        XCTAssertEqual(next, "late-message", "a message after the timeout must not be lost")
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testEdgeSignallingDeliversLateHostCandidates() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps({"t": "hello.ok"}))
            await ws.send(json.dumps({"t": "peer.accepted"}))
            await ws.recv()
            await ws.send(json.dumps({"type": "answer", "sdp": "v=0 answer"}))
            await asyncio.sleep(0.25)
            await ws.send(json.dumps({"type": "candidate", "candidate": {"candidate": "late-candidate"}}))
            await ws.send(json.dumps({"type": "answer", "sdp": "v=0 duplicate", "candidates": ["late-answer-candidate"]}))
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let hostKey = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: "host_edge",
            name: "Edge",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge",
            scope: .member,
            edgeURL: "ws://127.0.0.1:\(server.port)"
        )
        let connection = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey
        )
        defer { Task { await connection.close() } }
        let arrivals = LockedStringBox()
        let observer = await connection.addHostCandidateObserver { candidate in
            arrivals.append(candidate)
        }
        try await connection.connect()
        let result = try await connection.request(
            method: "link.offer",
            params: ["sdp": .string("v=0 offer")],
            opId: nil
        )
        XCTAssertEqual(result["answer_sdp"]?.stringValue, "v=0 answer")
        let deadline = Date().addingTimeInterval(2)
        while Date() < deadline, arrivals.values.count < 2 {
            try? await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertEqual(arrivals.values, ["late-candidate", "late-answer-candidate"])
        await connection.removeHostCandidateObserver(observer)
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testRemoteConnectionFactoryOwnsSignaling() async throws {
        let keyStore = makeKeyStore()
        defer { keyStore.deleteAllKeys() }
        let hostKey = DeviceSigningKey()
        let hostID = "host_factory"
        _ = try keyStore.signingKey(for: hostID)
        let fingerprint = HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey)
        func profile(direct: Bool, edge: Bool) -> RemoteHostProfile {
            RemoteHostProfile(
                hostID: hostID,
                name: "Factory Host",
                hostPubkey: hostKey.publicKeyBase64URL,
                hostPubkeyFp: fingerprint,
                deviceID: "dev_factory",
                scope: .member,
                directURL: direct ? "wss://127.0.0.1:9/ws" : nil,
                edgeURL: edge ? "https://edge.example" : nil
            )
        }
        let direct = try RemoteConnectionFactory.makeConnection(
            profile: profile(direct: true, edge: false),
            keyStore: keyStore
        )
        let directLink = try XCTUnwrap(direct as? LinkConnection)
        let directOwns = await directLink.ownsSignaling
        XCTAssertTrue(directOwns)
        await directLink.close()
        let directStatus = await directLink.status()
        XCTAssertEqual(directStatus, .closed)

        let edge = try RemoteConnectionFactory.makeConnection(
            profile: profile(direct: false, edge: true),
            keyStore: keyStore
        )
        let edgeLink = try XCTUnwrap(edge as? LinkConnection)
        let edgeOwns = await edgeLink.ownsSignaling
        XCTAssertTrue(edgeOwns)
        await edgeLink.close()
        let edgeStatus = await edgeLink.status()
        XCTAssertEqual(edgeStatus, .closed)

        let both = try RemoteConnectionFactory.makeConnection(
            profile: profile(direct: true, edge: true),
            keyStore: keyStore
        )
        XCTAssertTrue(both is FallbackConnection)
        await both.close()
    }

    func testHostCandidatesGoToClientAndNotBackToHost() async throws {
        let source = RecordingSignalingConnection()
        source.setHandler { method, params in
            switch method {
            case "link.offer":
                return [
                    "answer_sdp": .string("v=0 answer"),
                    "candidates": .array([.string("answer-candidate")]),
                ]
            case "link.candidate":
                return ["ok": .bool(true)]
            default:
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        }
        let client = RecordingLinkSignalingClient()
        let failures = LockedStringBox()
        let signaling = LinkSignaling(
            connection: source,
            client: client,
            onFailure: { error in failures.append(String(describing: error)) }
        )
        let deadline = Date().addingTimeInterval(2)
        while Date() < deadline, source.observerCount == 0 {
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(source.observerCount, 1)

        source.deliverHostCandidate("remote-before-answer")
        signaling.sendOffer(sdp: "v=0 offer")
        while Date() < deadline, client.recorded.count < 2 {
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(
            client.recorded,
            [
                "answer:v=0 answer:answer-candidate",
                "candidate:remote-before-answer",
            ],
            "a host candidate must reach the client after the answer, not be echoed to the host"
        )
        let requestMethods = source.requests.map(\.method)
        XCTAssertEqual(requestMethods, ["link.offer"])
        XCTAssertTrue(failures.values.isEmpty)

        source.deliverHostCandidate("remote-after-answer")
        signaling.sendCandidate(candidate: "local-candidate")
        let afterDeadline = Date().addingTimeInterval(2)
        while Date() < afterDeadline {
            let methods = source.requests.map(\.method)
            if client.recorded.contains("candidate:remote-after-answer"),
               methods.contains("link.candidate") {
                break
            }
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(client.recorded.contains("candidate:remote-after-answer"))
        XCTAssertTrue(source.requests.contains { request in
            request.method == "link.candidate"
                && request.params["candidate"]?.stringValue == "local-candidate"
        })
        XCTAssertFalse(source.requests.contains { request in
            request.method == "link.candidate"
                && request.params["candidate"]?.stringValue == "remote-after-answer"
        })
        XCTAssertFalse(client.recorded.contains("candidate:local-candidate"))
    }

    func testEdgeSignallingOwnedByLinkConnectionClosesAndReconnects() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps({"t": "hello.ok"}))
            await ws.send(json.dumps({"t": "peer.accepted"}))
            try:
                while True:
                    await ws.recv()
            except Exception:
                pass
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let hostKey = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: "host_edge_owned",
            name: "Edge",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge",
            scope: .member,
            edgeURL: "ws://127.0.0.1:\(server.port)"
        )
        let connection = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey
        )
        defer { Task { await connection.close() } }
        let link = LinkConnection(signaling: connection, ownsSignaling: true)
        try await connection.connect()
        let first = await connection.status()
        XCTAssertEqual(first, .connected)

        await link.close()
        let closed = await connection.status()
        XCTAssertEqual(closed, .closed, "closing the link must close its edge signaling socket")

        try await connection.connect()
        let reconnected = await connection.status()
        XCTAssertEqual(reconnected, .connected, "the edge signaling must connect again after close")
        await connection.close()
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testCoalescedForegroundRunDoesNotInvalidateGeneration() async throws {
        let profile = RemoteHostProfile(
            hostID: "host_a",
            name: "A",
            hostPubkey: DeviceSigningKey().publicKeyBase64URL,
            hostPubkeyFp: "fp",
            deviceID: "dev_a",
            scope: .member,
            directURL: "wss://a.example/ws"
        )
        let controller = LoggingController(hostID: "host_a")
        let started = AsyncGate()
        let joined = AsyncGate()
        let release = AsyncGate()
        let manager = RemoteLifecycleManager(
            profilesProvider: {
                await started.signal()
                await release.wait()
                return [profile]
            },
            controllerFactory: { _ in controller },
            onForegroundJoin: {
                Task { await joined.signal() }
            }
        )
        let first = Task { await manager.enterForeground() }
        await started.wait()
        let second = Task { await manager.enterForeground() }
        await joined.wait()
        await release.signal()
        await first.value
        await second.value
        XCTAssertEqual(controller.recordedEvents, ["resume"])
    }

    func testEdgePeerReconnectsAfterSocketDrop() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            try:
                await ws.recv()
                await ws.send(json.dumps({"t": "hello.ok"}))
                await ws.send(json.dumps({"t": "peer.accepted"}))
                await ws.recv()
                await ws.send(json.dumps({"type": "answer", "sdp": "v=0 answer"}))
                await asyncio.sleep(0.05)
                await ws.close()
            except Exception:
                pass
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let hostKey = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: "host_edge",
            name: "Edge",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge",
            scope: .member,
            edgeURL: "ws://127.0.0.1:\(server.port)"
        )
        let connection = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey
        )
        defer { Task { await connection.close() } }
        try await connection.connect()
        let first = try await connection.request(
            method: "link.offer",
            params: ["sdp": .string("v=0 offer")],
            opId: nil
        )
        XCTAssertEqual(first["answer_sdp"]?.stringValue, "v=0 answer")
        let deadline = Date().addingTimeInterval(2)
        var status = await connection.status()
        while Date() < deadline, status == .connected {
            try? await Task.sleep(for: .milliseconds(20))
            status = await connection.status()
        }
        XCTAssertNotEqual(status, .connected, "a dropped edge socket must leave connected state")
        try await connection.connect()
        let second = try await connection.request(
            method: "link.offer",
            params: ["sdp": .string("v=0 offer 2")],
            opId: nil
        )
        XCTAssertEqual(second["answer_sdp"]?.stringValue, "v=0 answer")
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testEdgePeerReplacesPendingOfferWaiter() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps({"t": "hello.ok"}))
            await ws.send(json.dumps({"t": "peer.accepted"}))
            await ws.recv()
            open(f"/tmp/sevn-edge-first-{port}", "w").write("1")
            await ws.recv()
            await ws.send(json.dumps({"type": "answer", "sdp": "second-answer"}))
            await asyncio.Future()
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let hostKey = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: "host_edge",
            name: "Edge",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge",
            scope: .member,
            edgeURL: "ws://127.0.0.1:\(server.port)"
        )
        let connection = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey
        )
        defer { Task { await connection.close() } }
        try await connection.connect()
        let marker = URL(fileURLWithPath: "/tmp/sevn-edge-first-\(server.port)")
        try? FileManager.default.removeItem(at: marker)
        defer { try? FileManager.default.removeItem(at: marker) }
        let first = Task {
            try await connection.request(
                method: "link.offer",
                params: ["sdp": .string("first-offer")],
                opId: nil
            )
        }
        let seenDeadline = Date().addingTimeInterval(5)
        while Date() < seenDeadline, !FileManager.default.fileExists(atPath: marker.path) {
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path))
        let second = try await connection.request(
            method: "link.offer",
            params: ["sdp": .string("second-offer")],
            opId: nil
        )
        XCTAssertEqual(second["answer_sdp"]?.stringValue, "second-answer")
        let settled = await withTaskGroup(of: Bool.self) { group in
            group.addTask {
                do {
                    _ = try await first.value
                    return false
                } catch {
                    return true
                }
            }
            group.addTask {
                try? await Task.sleep(for: .seconds(2))
                return false
            }
            let result = await group.next() ?? false
            group.cancelAll()
            return result
        }
        XCTAssertTrue(settled, "a replaced offer waiter must be resumed with an error")
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testBackgroundDisconnectAndForegroundSync() async throws {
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
            backgroundDelay: .milliseconds(1_200)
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
            backgroundDelay: .milliseconds(1_200)
        )
        await syncManager.enterForeground()
        XCTAssertEqual(syncController.lastSyncedSeq, 5)
        await syncManager.enterBackground()
        await syncManager.enterForeground()
        await syncManager.waitForBackgroundDisconnect()
        XCTAssertEqual(syncController.recordedEvents, ["resume", "resume"])
    }

    func testBGRefreshSyncsActiveHost() async throws {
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

    func testKeychainReadErrorsNeverCreateReplacementKeys() throws {
        let keychain = MemoryKeychain()
        let store = DeviceKeyStore(
            service: "bot.sevn.tests.keychain.\(UUID().uuidString)",
            accessGroup: nil,
            keychain: keychain
        )
        let original = try store.signingKey(for: "host_read_error")
        let originalPush = try store.pushKey(for: "host_read_error")
        keychain.failureStatus = errSecInteractionNotAllowed
        XCTAssertThrowsError(try store.signingKey(for: "host_read_error")) { error in
            XCTAssertEqual(error as? DeviceIdentityError, .keychain(errSecInteractionNotAllowed))
        }
        XCTAssertThrowsError(try store.pushKey(for: "host_read_error")) { error in
            XCTAssertEqual(error as? DeviceIdentityError, .keychain(errSecInteractionNotAllowed))
        }
        keychain.failureStatus = nil
        XCTAssertEqual(try store.loadSigningKey(for: "host_read_error")?.rawPublicKey, original.rawPublicKey)
        XCTAssertEqual(try store.loadPushKey(for: "host_read_error")?.rawPublicKey, originalPush.rawPublicKey)
        keychain.resetActivity()
        let replaced = try store.regenerateSigningKey(for: "host_read_error")
        XCTAssertNotEqual(replaced.rawPublicKey, original.rawPublicKey)
        XCTAssertTrue(keychain.deletedAccounts.isEmpty, "SecItemUpdate must replace without deleting first")
        XCTAssertTrue(keychain.updatedAccounts.contains("ed25519.host_read_error"))
    }

    func testReconcilerSkipsWhenAppGroupContainerIsUnavailable() throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-fallback-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let profiles = AppGroupProfileStore(directory: directory, sharedContainerAvailable: false)
        let keychain = MemoryKeychain()
        let store = DeviceKeyStore(
            service: "bot.sevn.tests.reconcile.\(UUID().uuidString)",
            accessGroup: nil,
            keychain: keychain
        )
        let key = try store.signingKey(for: "host_keep_me")
        XCTAssertTrue(keychain.hasItem(service: store.service, account: "ed25519.host_keep_me"))
        let removed = try IdentityReconciler.reconcile(profiles: profiles, keyStore: store)
        XCTAssertEqual(removed, [])
        XCTAssertNotNil(try store.loadSigningKey(for: "host_keep_me"))
        XCTAssertEqual(key.rawPublicKey.count, 32)
    }

    func testProfileStoreSkipsAndReportsInvalidProfile() throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-profiles-invalid-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = AppGroupProfileStore(directory: directory)
        let hostKey = DeviceSigningKey()
        let valid = RemoteHostProfile(
            hostID: "host_valid",
            name: "Valid",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_1",
            scope: .member,
            directURL: "wss://valid.example/ws"
        )
        try store.save([valid])
        let raw = try Data(contentsOf: store.fileURL)
        var array = try XCTUnwrap(JSONSerialization.jsonObject(with: raw) as? [[String: Any]])
        array.append(["host_id": "host_invalid", "name": "Broken", "url": "not valid"])
        let data = try JSONSerialization.data(withJSONObject: array)
        try data.write(to: store.fileURL)
        let loaded = try store.loadWithIssues()
        XCTAssertEqual(loaded.profiles.map(\.hostID), ["host_valid"])
        XCTAssertEqual(loaded.invalid.map(\.hostID), ["host_invalid"])
        XCTAssertEqual(loaded.invalid.first?.error, .invalidPairing)
        XCTAssertEqual(try store.load().map(\.hostID), ["host_valid"])
        // Reconciliation retains the key of an invalid profile so fixing its record keeps the pairing.
        let keychain = MemoryKeychain()
        let keyStore = DeviceKeyStore(
            service: "bot.sevn.tests.invalid.\(UUID().uuidString)",
            accessGroup: nil,
            keychain: keychain
        )
        _ = try keyStore.signingKey(for: "host_valid")
        _ = try keyStore.signingKey(for: "host_invalid")
        _ = try keyStore.signingKey(for: "host_stale")
        let removed = try IdentityReconciler.reconcile(profiles: store, keyStore: keyStore)
        XCTAssertEqual(removed, ["host_stale"])
        XCTAssertNotNil(try keyStore.loadSigningKey(for: "host_invalid"))
    }

    func testProfileMutationsPreserveEntriesThatCouldNotBeRead() throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-profiles-preserve-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = AppGroupProfileStore(directory: directory)
        let hostA = DeviceSigningKey()
        let hostB = DeviceSigningKey()
        let validA = RemoteHostProfile(
            hostID: "host_a",
            name: "A",
            hostPubkey: hostA.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostA.rawPublicKey),
            deviceID: "dev_a",
            scope: .member,
            directURL: "wss://a.example/ws"
        )
        let validB = RemoteHostProfile(
            hostID: "host_b",
            name: "B",
            hostPubkey: hostB.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostB.rawPublicKey),
            deviceID: "dev_b",
            scope: .member,
            directURL: "wss://b.example/ws"
        )
        try store.save([validA])
        let raw = try Data(contentsOf: store.fileURL)
        var array = try XCTUnwrap(JSONSerialization.jsonObject(with: raw) as? [[String: Any]])
        array.append(["host_id": "host_invalid", "name": "Broken", "url": "not a url"])
        try JSONSerialization.data(withJSONObject: array).write(to: store.fileURL)

        let keychain = MemoryKeychain()
        let keyStore = DeviceKeyStore(
            service: "bot.sevn.tests.preserve.\(UUID().uuidString)",
            accessGroup: nil,
            keychain: keychain
        )
        _ = try keyStore.signingKey(for: "host_a")
        _ = try keyStore.signingKey(for: "host_invalid")

        try store.upsert(validB)
        let afterUpsert = try store.loadWithIssues()
        XCTAssertEqual(afterUpsert.profiles.map(\.hostID).sorted(), ["host_a", "host_b"])
        XCTAssertEqual(afterUpsert.invalid.map(\.hostID), ["host_invalid"])
        let afterUpsertRaw = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: store.fileURL)) as? [[String: Any]]
        )
        XCTAssertTrue(afterUpsertRaw.contains { $0["host_id"] as? String == "host_invalid" })
        let removedAfterUpsert = try IdentityReconciler.reconcile(profiles: store, keyStore: keyStore)
        XCTAssertEqual(removedAfterUpsert, [])
        XCTAssertNotNil(try keyStore.loadSigningKey(for: "host_invalid"))

        try store.delete(hostID: "host_a")
        let afterDelete = try store.loadWithIssues()
        XCTAssertEqual(afterDelete.profiles.map(\.hostID), ["host_b"])
        XCTAssertEqual(afterDelete.invalid.map(\.hostID), ["host_invalid"])
        let afterDeleteRaw = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: store.fileURL)) as? [[String: Any]]
        )
        XCTAssertTrue(afterDeleteRaw.contains { $0["host_id"] as? String == "host_invalid" })
    }

    func testEdgePeerEarlyRejectionFailsConnectImmediately() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps({"t": "hello.ok"}))
            await ws.send(json.dumps({"t": "peer.rejected"}))
            await asyncio.sleep(2)
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let hostKey = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: "host_edge",
            name: "Edge",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge",
            scope: .member,
            edgeURL: "ws://127.0.0.1:\(server.port)"
        )
        let connection = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey
        )
        defer { Task { await connection.close() } }
        let clock = ContinuousClock()
        let start = clock.now
        do {
            try await connection.connect()
            XCTFail("expected early peer.rejected to fail connect")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .unauthorized)
        }
        XCTAssertLessThan(clock.now - start, .seconds(2), "early failure must not wait for the timeout")
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testEdgePeerEarlySocketCloseFailsConnectImmediately() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps({"t": "hello.ok"}))
            await ws.close()
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let hostKey = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: "host_edge",
            name: "Edge",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge",
            scope: .member,
            edgeURL: "ws://127.0.0.1:\(server.port)"
        )
        let connection = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey
        )
        defer { Task { await connection.close() } }
        let clock = ContinuousClock()
        let start = clock.now
        do {
            try await connection.connect()
            XCTFail("expected early socket close to fail connect")
        } catch let error as ConnectionError {
            if case .transport(let reason) = error {
                XCTAssertTrue(reason.contains("closed"), reason)
            } else {
                XCTFail("unexpected error \(error)")
            }
        }
        XCTAssertLessThan(clock.now - start, .seconds(2), "early close must not wait for the timeout")
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }
    func testEdgePeerFetchesTurnAfterPeerAcceptedAndOnReconnect() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, os, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps({"t": "hello.ok"}))
            open(f"/tmp/sevn-turn-hello-{port}", "w").write("1")
            while not os.path.exists(f"/tmp/sevn-turn-release-{port}"):
                await asyncio.sleep(0.01)
            await ws.send(json.dumps({"t": "peer.accepted"}))
            try:
                while True:
                    await ws.recv()
            except Exception:
                pass
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let helloMarker = URL(fileURLWithPath: "/tmp/sevn-turn-hello-\(server.port)")
        let releaseMarker = URL(fileURLWithPath: "/tmp/sevn-turn-release-\(server.port)")
        try? FileManager.default.removeItem(at: helloMarker)
        try? FileManager.default.removeItem(at: releaseMarker)
        defer {
            try? FileManager.default.removeItem(at: helloMarker)
            try? FileManager.default.removeItem(at: releaseMarker)
        }
        let hostKey = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: "host_edge_turn",
            name: "Edge",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge_turn",
            scope: .member,
            edgeURL: "ws://127.0.0.1:\(server.port)"
        )
        let recorder = RelayFetchRecorder(
            responses: [
                RelayTurnResponse(
                    statusCode: 200,
                    data: try relayCredentialJSON(
                        username: "hidden-username",
                        credential: "hidden-credential"
                    )
                )
            ]
        )
        let connection = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey,
            relayFetcher: { request in try await recorder.fetch(request) },
            relayFetchTimeout: .seconds(2)
        )
        defer { Task { await connection.close() } }

        let connecting = Task { try await connection.connect() }
        let helloDeadline = Date().addingTimeInterval(5)
        while Date() < helloDeadline, !FileManager.default.fileExists(atPath: helloMarker.path) {
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: helloMarker.path))
        let beforeAccept = await recorder.requestCount
        XCTAssertEqual(beforeAccept, 0, "TURN must not be fetched before peer.accepted")
        do {
            _ = try await connection.relayCredentials()
            XCTFail("relay credentials must require an accepted peer")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .notConnected)
        }
        let stillBeforeAccept = await recorder.requestCount
        XCTAssertEqual(stillBeforeAccept, 0)

        FileManager.default.createFile(atPath: releaseMarker.path, contents: Data())
        try await connecting.value
        let credentials = try await connection.relayCredentials()
        XCTAssertEqual(credentials.hostID, "host_edge_turn")
        XCTAssertEqual(credentials.deviceID, "dev_edge_turn")
        XCTAssertEqual(credentials.username, "hidden-username")
        XCTAssertEqual(credentials.credential, "hidden-credential")
        XCTAssertEqual(credentials.ttl, 3600)
        let requests = await recorder.requests
        XCTAssertEqual(requests.count, 1)
        let request = try XCTUnwrap(requests.first)
        XCTAssertEqual(request.httpMethod, "POST")
        XCTAssertEqual(
            request.url?.absoluteString,
            "http://127.0.0.1:\(server.port)/v1/turn"
        )
        XCTAssertEqual(request.value(forHTTPHeaderField: "Content-Type"), "application/json")
        let body = try XCTUnwrap(request.httpBody)
        let sent = try XCTUnwrap(JSONSerialization.jsonObject(with: body) as? [String: String])
        XCTAssertEqual(sent["host_id"], "host_edge_turn")
        XCTAssertEqual(sent["device_id"], "dev_edge_turn")
        XCTAssertFalse(String(describing: credentials).contains("hidden-username"))
        XCTAssertFalse(String(describing: credentials).contains("hidden-credential"))
        XCTAssertFalse(String(reflecting: credentials).contains("hidden-username"))
        XCTAssertFalse(String(reflecting: credentials).contains("hidden-credential"))

        await connection.close()
        try await connection.connect()
        _ = try await connection.relayCredentials()
        let afterReconnect = await recorder.requestCount
        XCTAssertEqual(afterReconnect, 2, "every new attempt fetches fresh TURN credentials")
        await connection.close()
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testEdgeTurnResponseErrorsLimitsTimeoutAndRequestPolicy() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps({"t": "hello.ok"}))
            await ws.send(json.dumps({"t": "peer.accepted"}))
            try:
                while True:
                    await ws.recv()
            except Exception:
                pass
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let hostKey = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: "host_edge_errors",
            name: "Edge",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge_errors",
            scope: .member,
            edgeURL: "ws://127.0.0.1:\(server.port)"
        )
        let valid = try relayCredentialJSON(username: "u", credential: "p")
        let oversized = Data(repeating: 0x20, count: EdgePeerSignallingConnection.maxTurnResponseBytes + 1)
        let recorder = RelayFetchRecorder(responses: [
            RelayTurnResponse(statusCode: 403, data: Data("{\"error\":\"unknown_peer\"}".utf8)),
            RelayTurnResponse(statusCode: 302, data: Data()),
            RelayTurnResponse(statusCode: 200, data: Data("not json".utf8)),
            RelayTurnResponse(statusCode: 200, data: Data("{\"urls\":[],\"username\":\"u\",\"credential\":\"p\"}".utf8)),
            RelayTurnResponse(statusCode: 200, data: oversized),
            RelayTurnResponse(statusCode: 200, data: valid),
        ])
        let connection = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey,
            relayFetcher: { request in try await recorder.fetch(request) }
        )
        defer { Task { await connection.close() } }
        try await connection.connect()
        do {
            _ = try await connection.relayCredentials()
            XCTFail("403 must fail the attempt")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .transport("peer_retry"))
        }
        for _ in 0..<4 {
            do {
                _ = try await connection.relayCredentials()
                XCTFail("bad TURN response must fail the attempt")
            } catch let error as ConnectionError {
                XCTAssertEqual(error, .transport("turn_failed"))
            }
        }
        let accepted = try await connection.relayCredentials()
        XCTAssertEqual(accepted.ttl, 3600)
        await connection.close()

        let slow = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey,
            relayFetcher: { _ in
                try await Task.sleep(for: .seconds(3))
                return RelayTurnResponse(statusCode: 200, data: valid)
            },
            relayFetchTimeout: .seconds(1)
        )
        defer { Task { await slow.close() } }
        try await slow.connect()
        let clock = ContinuousClock()
        let start = clock.now
        do {
            _ = try await slow.relayCredentials()
            XCTFail("a stalled TURN fetch must time out")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .transport("turn_failed"))
        }
        XCTAssertLessThan(clock.now - start, .seconds(2))
        await slow.close()

        XCTAssertNoThrow(
            try EdgePeerSignallingConnection.relayRequest(
                edgeURL: URL(string: "https://edge.example")!,
                hostID: "h",
                deviceID: "d"
            )
        )
        XCTAssertNoThrow(
            try EdgePeerSignallingConnection.relayRequest(
                edgeURL: URL(string: "http://127.0.0.1:8787")!,
                hostID: "h",
                deviceID: "d"
            )
        )
        XCTAssertThrowsError(
            try EdgePeerSignallingConnection.relayRequest(
                edgeURL: URL(string: "http://edge.example")!,
                hostID: "h",
                deviceID: "d"
            )
        )
        XCTAssertThrowsError(
            try EdgePeerSignallingConnection.relayRequest(
                edgeURL: URL(string: "ftp://edge.example")!,
                hostID: "h",
                deviceID: "d"
            )
        )
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testLinkConnectionFetchesRelayBeforeCreatingClientAndRetries() async throws {
        let credentials = EdgeRelayCredentials(
            hostID: "host_order",
            deviceID: "dev_order",
            urls: ["turn:relay.example:3478?transport=udp"],
            username: "hidden-user",
            credential: "hidden-pass",
            ttl: 3600
        )
        let direct = WebSocketConnection(
            url: URL(string: "wss://host.example/ws")!,
            token: "t"
        )
        let directCredentials = try await LinkConnection.relayCredentials(from: direct)
        XCTAssertNil(directCredentials, "direct signalling must never ask for TURN")

        let conforming = RecordingRelaySignalingConnection(
            results: [.success(credentials)]
        )
        let fetched = try await LinkConnection.relayCredentials(from: conforming)
        XCTAssertEqual(fetched, credentials)
        let fetchCalls = await conforming.relayCallCount
        XCTAssertEqual(fetchCalls, 1)

        let retrying = RecordingRelaySignalingConnection(
            results: [.failure(.transport("peer_retry"))]
        )
        let link = LinkConnection(
            signaling: retrying,
            handshakeTimeout: .seconds(2),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 10
        )
        defer { Task { await link.close() } }
        let connecting = Task { try await link.connect() }
        let deadline = Date().addingTimeInterval(3)
        while Date() < deadline, await retrying.relayCallCount < 2 {
            try? await Task.sleep(for: .milliseconds(10))
        }
        let retryCount = await retrying.relayCallCount
        XCTAssertGreaterThanOrEqual(retryCount, 2, "a retryable TURN failure must retry")
        let status = await link.status()
        XCTAssertNotEqual(status, ConnectionStatus.unauthorized)
        let requests = retrying.requests
        XCTAssertFalse(requests.contains { $0.method == "link.offer" })
        await link.close()
        _ = await connecting.result

        let failing = RecordingRelaySignalingConnection(
            results: [.failure(.transport("turn_failed"))]
        )
        let failingLink = LinkConnection(
            signaling: failing,
            handshakeTimeout: .seconds(2),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 10
        )
        defer { Task { await failingLink.close() } }
        let bad = Task { try await failingLink.connect() }
        let badDeadline = Date().addingTimeInterval(3)
        while Date() < badDeadline, await failing.relayCallCount < 1 {
            try? await Task.sleep(for: .milliseconds(10))
        }
        let badCalls = await failing.relayCallCount
        XCTAssertGreaterThanOrEqual(badCalls, 1)
        let badRequests = failing.requests
        XCTAssertFalse(badRequests.contains { $0.method == "link.offer" })
        await failingLink.close()
        _ = await bad.result
    }

    func testRemoteConnectionFactoryBudgetsCoverEdgeSequenceAndKeepDirectAtTenSeconds() async throws {
        let keyStore = makeKeyStore()
        defer { keyStore.deleteAllKeys() }
        let hostKey = DeviceSigningKey()
        let hostID = "host_budget_factory"
        _ = try keyStore.signingKey(for: hostID)
        let fingerprint = HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey)
        func profile(direct: Bool, edge: Bool) -> RemoteHostProfile {
            RemoteHostProfile(
                hostID: hostID,
                name: "Budget Host",
                hostPubkey: hostKey.publicKeyBase64URL,
                hostPubkeyFp: fingerprint,
                deviceID: "dev_budget_factory",
                scope: .member,
                directURL: direct ? "wss://127.0.0.1:9/ws" : nil,
                edgeURL: edge ? "https://edge.example" : nil
            )
        }
        let direct = try XCTUnwrap(
            RemoteConnectionFactory.makeConnection(
                profile: profile(direct: true, edge: false),
                keyStore: keyStore
            ) as? LinkConnection
        )
        let directTimeout = await direct.configuredHandshakeTimeout
        XCTAssertEqual(directTimeout, .seconds(10), "direct connections keep the 10 s deadline")
        await direct.close()

        let edge = try XCTUnwrap(
            RemoteConnectionFactory.makeConnection(
                profile: profile(direct: false, edge: true),
                keyStore: keyStore
            ) as? LinkConnection
        )
        let edgeTimeout = await edge.configuredHandshakeTimeout
        let edgeSeconds = Double(edgeTimeout.components.seconds)
            + Double(edgeTimeout.components.attoseconds) / 1e18
        let requiredSeconds = 8.0 + 15.0 + 8.0 + 8.0
        XCTAssertGreaterThanOrEqual(
            edgeSeconds,
            requiredSeconds,
            "edge deadline must cover socket open, acceptance, TURN fetch and allocation"
        )
        await edge.close()
    }

    #if os(macOS)
    func testLinkConnectionCloseCancelsHangingTurnAllocationPromptly() async throws {
        let silent = try SilentUDPServer()
        let credentials = EdgeRelayCredentials(
            hostID: "host_hang",
            deviceID: "dev_hang",
            urls: ["turn:127.0.0.1:\(silent.port)?transport=udp"],
            username: "hang-user",
            credential: "hang-pass",
            ttl: 3600
        )
        let signaling = RecordingRelaySignalingConnection(results: [.success(credentials)])
        let link = LinkConnection(
            signaling: signaling,
            handshakeTimeout: .seconds(30),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 10
        )
        let connecting = Task { try await link.connect() }
        let attemptReady = await waitUntilAsync(timeout: 3) {
            await link.hasCurrentAttempt
        }
        XCTAssertTrue(attemptReady)
        XCTAssertTrue(silent.waitForPacket(timeout: 2), "TURN allocation must have started")
        let clock = ContinuousClock()
        let started = clock.now
        await link.close()
        let elapsed = clock.now - started
        XCTAssertLessThan(elapsed, .seconds(1), "close must not wait for TURN allocation")
        let status = await link.status()
        XCTAssertEqual(status, .closed)
        _ = await connecting.result
        try await Task.sleep(for: .milliseconds(300))
        let requests = signaling.requests
        XCTAssertFalse(requests.contains { $0.method == "link.offer" }, "cancelled allocation must not connect")
        let settled = await link.status()
        XCTAssertEqual(settled, .closed)
    }
    #endif

    func testEdgeConnectOverallTimeoutClosesSocketAndLateAcceptedCannotConnect() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps({"t": "hello.ok"}))
            await asyncio.sleep(0.6)
            try:
                await ws.send(json.dumps({"t": "peer.accepted"}))
                await asyncio.sleep(0.5)
            except Exception:
                pass
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let hostKey = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: "host_edge_timeout",
            name: "Edge Timeout",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge_timeout",
            scope: .member,
            edgeURL: "ws://127.0.0.1:\(server.port)"
        )
        let connection = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey
        )
        defer { Task { await connection.close() } }
        let clock = ContinuousClock()
        let started = clock.now
        do {
            try await connection.connect(within: .milliseconds(200))
            XCTFail("expected the overall connect deadline to expire")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .timeout)
        }
        XCTAssertLessThan(clock.now - started, .seconds(1))
        let timedOutStatus = await connection.status()
        XCTAssertEqual(timedOutStatus, .closed)
        try await Task.sleep(for: .milliseconds(700))
        let lateStatus = await connection.status()
        XCTAssertNotEqual(lateStatus, .connected, "a late peer.accepted must not revive a timed-out socket")
        XCTAssertEqual(lateStatus, .closed)
        await connection.close()
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }

    func testEdgeConnectCancellationClosesSocketAndLateAcceptedCannotConnect() async throws {
        #if os(macOS)
        let server = try PythonWebSocketServer(script: """
        import asyncio, json, os, sys, websockets
        port = int(sys.argv[1])
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps({"t": "hello.ok"}))
            open(f"/tmp/sevn-edge-cancel-hello-{port}", "w").write("1")
            while not os.path.exists(f"/tmp/sevn-edge-cancel-release-{port}"):
                await asyncio.sleep(0.01)
            try:
                await ws.send(json.dumps({"t": "peer.accepted"}))
                await asyncio.sleep(0.4)
            except Exception:
                pass
        async def main():
            async with websockets.serve(handler, "127.0.0.1", port):
                print("READY", flush=True)
                await asyncio.Future()
        asyncio.run(main())
        """)
        defer { server.stop() }
        let helloMarker = URL(fileURLWithPath: "/tmp/sevn-edge-cancel-hello-\(server.port)")
        let releaseMarker = URL(fileURLWithPath: "/tmp/sevn-edge-cancel-release-\(server.port)")
        try? FileManager.default.removeItem(at: helloMarker)
        try? FileManager.default.removeItem(at: releaseMarker)
        defer {
            try? FileManager.default.removeItem(at: helloMarker)
            try? FileManager.default.removeItem(at: releaseMarker)
        }
        let hostKey = DeviceSigningKey()
        let profile = RemoteHostProfile(
            hostID: "host_edge_cancel",
            name: "Edge Cancel",
            hostPubkey: hostKey.publicKeyBase64URL,
            hostPubkeyFp: HandshakeVectorLayout.fingerprint(publicKey: hostKey.rawPublicKey),
            deviceID: "dev_edge_cancel",
            scope: .member,
            edgeURL: "ws://127.0.0.1:\(server.port)"
        )
        let connection = EdgePeerSignallingConnection(
            profile: profile,
            signingKey: DeviceSigningKey(),
            hostPublicKey: hostKey.rawPublicKey
        )
        defer { Task { await connection.close() } }
        let task = Task { try await connection.connect(within: .seconds(3)) }
        let deadline = Date().addingTimeInterval(4)
        while Date() < deadline, !FileManager.default.fileExists(atPath: helloMarker.path) {
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: helloMarker.path))
        let clock = ContinuousClock()
        let started = clock.now
        task.cancel()
        do {
            try await task.value
            XCTFail("cancelled connect must throw")
        } catch {
        }
        XCTAssertLessThan(clock.now - started, .seconds(1), "cancellation must close promptly")
        let cancelledStatus = await connection.status()
        XCTAssertEqual(cancelledStatus, .closed)
        FileManager.default.createFile(atPath: releaseMarker.path, contents: Data())
        try await Task.sleep(for: .milliseconds(700))
        let lateStatus = await connection.status()
        XCTAssertNotEqual(lateStatus, .connected, "a late peer.accepted must not revive a cancelled socket")
        XCTAssertEqual(lateStatus, .closed)
        await connection.close()
        #else
        throw XCTSkip("needs a local Python websocket server process")
        #endif
    }
}

private actor AsyncGate {
    private var signaled = false
    private var waiter: CheckedContinuation<Void, Never>?

    func signal() {
        signaled = true
        waiter?.resume()
        waiter = nil
    }

    func wait() async {
        if signaled { return }
        await withCheckedContinuation { continuation in
            if signaled {
                continuation.resume()
            } else {
                waiter = continuation
            }
        }
    }
}

private final class LockedStringBox: @unchecked Sendable {
    private let lock = NSLock()
    private var items: [String] = []

    func append(_ value: String) {
        lock.withLock { items.append(value) }
    }

    var values: [String] {
        lock.withLock { items }
    }
}

private actor FakeBackgroundExecution: BackgroundExecutionProviding {
    private(set) var began = 0
    private(set) var ended: [Int] = []
    private var next = 0

    func beginBackgroundTask(expiration: @escaping @Sendable () -> Void) async -> Int? {
        next += 1
        began += 1
        return next
    }

    func endBackgroundTask(_ id: Int) async {
        ended.append(id)
    }
}

#if os(macOS)
private final class PythonWebSocketServer: @unchecked Sendable {
    let port: Int
    private let process: Process
    private let scriptURL: URL

    init(script: String) throws {
        let path = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-ws-server-\(UUID().uuidString).py")
        try script.write(to: path, atomically: true, encoding: .utf8)
        scriptURL = path
        let python = TestPaths.repoRoot.appendingPathComponent(".venv/bin/python")
        let pythonPath = FileManager.default.isExecutableFile(atPath: python.path)
            ? python.path : "/usr/bin/python3"
        let listener = try Self.freePort()
        port = listener
        let ready = path.deletingLastPathComponent()
            .appendingPathComponent("sevn-ws-ready-\(UUID().uuidString)")
        FileManager.default.createFile(atPath: ready.path, contents: nil)
        let process = Process()
        process.executableURL = URL(fileURLWithPath: pythonPath)
        process.arguments = [path.path, String(listener)]
        process.standardOutput = FileHandle(forWritingAtPath: ready.path) ?? FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        try process.run()
        self.process = process
        let deadline = Date().addingTimeInterval(5)
        while Date() < deadline {
            let attributes = try? FileManager.default.attributesOfItem(atPath: ready.path)
            let size = (attributes?[.size] as? NSNumber)?.intValue ?? 0
            if size > 0 { break }
            Thread.sleep(forTimeInterval: 0.02)
        }
        try? FileManager.default.removeItem(at: ready)
    }

    func stop() {
        if process.isRunning { process.terminate() }
        try? FileManager.default.removeItem(at: scriptURL)
    }

    private static func freePort() throws -> Int {
        let descriptor = socket(AF_INET, SOCK_STREAM, 0)
        guard descriptor >= 0 else { throw NSError(domain: "PythonWebSocketServer", code: 1) }
        defer { close(descriptor) }
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = 0
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        let size = socklen_t(MemoryLayout<sockaddr_in>.size)
        let bound = withUnsafeMutablePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockaddrPointer in
                bind(descriptor, sockaddrPointer, size)
            }
        }
        guard bound == 0 else { throw NSError(domain: "PythonWebSocketServer", code: 2) }
        var actual = sockaddr_in()
        var actualSize = socklen_t(MemoryLayout<sockaddr_in>.size)
        let named = withUnsafeMutablePointer(to: &actual) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockaddrPointer in
                getsockname(descriptor, sockaddrPointer, &actualSize)
            }
        }
        guard named == 0 else { throw NSError(domain: "PythonWebSocketServer", code: 3) }
        return Int(UInt16(bigEndian: actual.sin_port))
    }
}
#endif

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


private final class RecordingLinkSignalingClient: LinkSignalingClient, @unchecked Sendable {
    private let lock = NSLock()
    private var events: [String] = []

    var recorded: [String] { lock.withLock { events } }

    func onAnswer(sdp: String, candidates: [String]) {
        lock.withLock {
            events.append("answer:\(sdp):\(candidates.joined(separator: ","))")
        }
    }

    func onCandidate(candidate: String) {
        lock.withLock { events.append("candidate:\(candidate)") }
    }
}


private func relayCredentialJSON(username: String, credential: String) throws -> Data {
    try JSONSerialization.data(withJSONObject: [
        "urls": ["turn:relay.example:3478?transport=udp"],
        "username": username,
        "credential": credential,
        "ttl": 3600,
    ])
}

private final class RelayFetchRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private let responses: [RelayTurnResponse]
    private var stored: [URLRequest] = []

    init(responses: [RelayTurnResponse]) {
        self.responses = responses
    }

    var requestCount: Int { lock.withLock { stored.count } }
    var requests: [URLRequest] { lock.withLock { stored } }

    func fetch(_ request: URLRequest) async throws -> RelayTurnResponse {
        let response: RelayTurnResponse = lock.withLock {
            stored.append(request)
            return responses[min(stored.count - 1, responses.count - 1)]
        }
        return response
    }
}

private final class RecordingRelaySignalingConnection: RecordingSignalingConnection, RelayCredentialsDelivering, @unchecked Sendable {
    private let relayLock = NSLock()
    private let results: [Result<EdgeRelayCredentials, ConnectionError>]
    private var calls = 0

    init(results: [Result<EdgeRelayCredentials, ConnectionError>]) {
        self.results = results
        super.init()
    }

    var relayCallCount: Int { relayLock.withLock { calls } }

    func relayCredentials() async throws -> EdgeRelayCredentials {
        let result = relayLock.withLock {
            let current = results[min(calls, results.count - 1)]
            calls += 1
            return current
        }
        return try result.get()
    }
}

private final class SlowRelaySignalingConnection: RecordingSignalingConnection, RelayCredentialsDelivering, @unchecked Sendable {
    private let credentials: EdgeRelayCredentials
    private let delay: Duration
    private let relayLock = NSLock()
    private var calls = 0

    init(credentials: EdgeRelayCredentials, delay: Duration) {
        self.credentials = credentials
        self.delay = delay
        super.init()
    }

    var relayCallCount: Int { relayLock.withLock { calls } }

    func relayCredentials() async throws -> EdgeRelayCredentials {
        relayLock.withLock { calls += 1 }
        try await Task.sleep(for: delay)
        return credentials
    }
}

private func waitUntilAsync(
    timeout: TimeInterval = 2,
    _ condition: @escaping @Sendable () async -> Bool
) async -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        if await condition() { return true }
        try? await Task.sleep(for: .milliseconds(5))
    }
    return await condition()
}

#if os(macOS)
private final class SilentUDPServer: @unchecked Sendable {
    let port: UInt16
    private let fd: Int32

    init() throws {
        let descriptor = socket(AF_INET, SOCK_DGRAM, 0)
        guard descriptor >= 0 else {
            throw NSError(domain: "SilentUDPServer", code: 1)
        }
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        address.sin_port = 0
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(descriptor, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bound == 0 else {
            close(descriptor)
            throw NSError(domain: "SilentUDPServer", code: 2)
        }
        var local = sockaddr_in()
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        let named = withUnsafeMutablePointer(to: &local) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                getsockname(descriptor, $0, &length)
            }
        }
        guard named == 0 else {
            close(descriptor)
            throw NSError(domain: "SilentUDPServer", code: 3)
        }
        self.fd = descriptor
        self.port = UInt16(bigEndian: local.sin_port)
    }

    func waitForPacket(timeout: TimeInterval) -> Bool {
        var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
        let ready = poll(&descriptor, 1, Int32(timeout * 1000))
        guard ready > 0 else { return false }
        var buffer = [UInt8](repeating: 0, count: 2048)
        _ = recv(fd, &buffer, buffer.count, 0)
        return true
    }

    deinit {
        close(fd)
    }
}
#endif
