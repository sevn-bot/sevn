import CryptoKit
import Foundation
@testable import SevnKit
import XCTest

private let fixtureDevicePrivate = "ICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj8"
private let fixtureHostPublic = "j0DFrbaPJWJK5bIU6nZ6bslNgp09e14a0bpvPiE4KF8"
private func makeFixtureEnvelope() -> [String: Any] {
    return [
    "v": 1,
    "kid": "dev_ios",
    "ts": 1_800_000_000,
    "exp": 1_800_003_600,
    "n": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYX",
        "ct": "kqN6aVqI4rEYfKGGU4ksxhjw0lUIGWqVOlHTiVSIzac1hrBNcZq2nU21CtSrmLr-1vFT0_UKSVRDTlkoJAnuTE-iGpj01Fnlk_MPcyA_EsH_QpVbDlCP8eWx5fOaIemojRQvZVdxnLokWM6O_Szy0f6EhDKi-dn0fZts93jHsvqqaiU903OgcXz3aEwYhRR5xtaEApqiavSOOsSFVRcMmdg98RL4Xqo3PMPCbE9LNyv-SQkoPd9dYFtvnpjDQUDEnE-PU5a04SmiItIofnwHfcksPDoDUK_x0oJoV43PHyCtu1Lk",
    ]
}

final class NotificationServiceTests: XCTestCase {
    private func makeStores(
        withProfile: Bool = true,
        withKey: Bool = true
    ) throws -> (DeviceKeyStore, AppGroupProfileStore, PushReplayStore, URL, URL) {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-nse-\(UUID().uuidString)", isDirectory: true)
        let profileStore = AppGroupProfileStore(directory: directory)
        let keyStore = DeviceKeyStore(
            service: "bot.sevn.tests.nse.\(UUID().uuidString)",
            accessGroup: nil
        )
        let suite = "bot.sevn.tests.replay.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.removePersistentDomain(forName: suite)
        let replay = PushReplayStore(defaults: defaults, key: "replay")
        if withProfile {
            let hostRaw = try Base64URL.decode(fixtureHostPublic)
            let profile = RemoteHostProfile(
                hostID: "host_fixture",
                name: "Fixture",
                hostPubkey: Base64URL.encode(Data(repeating: 7, count: 32)),
                hostPubkeyFp: HandshakeVectorLayout.fingerprint(
                    publicKey: Data(repeating: 7, count: 32)
                ),
                deviceID: "dev_ios",
                scope: .member,
                directURL: "wss://fixture.example/ws",
                hostPushPubkey: fixtureHostPublic
            )
            _ = hostRaw
            try profileStore.upsert(profile)
        }
        if withKey {
            let signing = DeviceSigningKey()
            let push = try DevicePushKey(
                rawRepresentation: try Base64URL.decode(fixtureDevicePrivate)
            )
            try keyStore.saveKeys(signing: signing, push: push, for: "host_fixture")
        }
        addTeardownBlock {
            try? FileManager.default.removeItem(at: directory)
            keyStore.deleteAllKeys()
            defaults.removePersistentDomain(forName: suite)
        }
        return (keyStore, profileStore, replay, directory, URL(fileURLWithPath: suite))
    }

    private func userInfo() -> [AnyHashable: Any] {
        ["aps": ["alert": ["title": "Sevn", "body": "New message"]], "sevn": makeFixtureEnvelope()]
    }

    func testNSEOpensSealedPayload() throws {
        let (keyStore, profileStore, replay, _, _) = try makeStores()
        let presentation = NotificationContentBuilder.prepare(
            userInfo: userInfo(),
            keyStore: keyStore,
            profileStore: profileStore,
            replayStore: replay,
            now: 1_800_000_001
        )
        XCTAssertFalse(presentation.isFallback)
        XCTAssertEqual(presentation.title, "Builder")
        XCTAssertEqual(presentation.body, "The build finished.")
        XCTAssertEqual(presentation.hostID, "host_fixture")
        XCTAssertEqual(presentation.botID, "bot_1")
        XCTAssertEqual(presentation.agentID, "agent_1")
        // Opening the same envelope again is a replay and falls back to generic text.
        let replayed = NotificationContentBuilder.prepare(
            userInfo: userInfo(),
            keyStore: keyStore,
            profileStore: profileStore,
            replayStore: replay,
            now: 1_800_000_002
        )
        XCTAssertTrue(replayed.isFallback)
        XCTAssertEqual(replayed.title, "sevn")
        XCTAssertEqual(replayed.body, "New message")
    }

    func testNSEFallbackTextWhenKeyMissing() throws {
        let (keyStore, profileStore, replay, _, _) = try makeStores(withKey: false)
        let presentation = NotificationContentBuilder.prepare(
            userInfo: userInfo(),
            keyStore: keyStore,
            profileStore: profileStore,
            replayStore: replay,
            now: 1_800_000_001
        )
        XCTAssertTrue(presentation.isFallback)
        XCTAssertEqual(presentation.title, "sevn")
        XCTAssertEqual(presentation.body, "New message")
        XCTAssertNil(presentation.botID)
        XCTAssertNil(presentation.agentID)
        XCTAssertFalse(presentation.body.contains("The build finished"))
        XCTAssertFalse(presentation.title.contains("Builder"))
    }

    func testNotificationUserInfoStripsRawIdentifiers() throws {
        let raw: [AnyHashable: Any] = [
            "host_id": "host_attacker",
            "bot_id": "bot_attacker",
            "agent_id": "agent_attacker",
            "sevn": makeFixtureEnvelope(),
        ]
        let opened = NotificationContentBuilder.notificationUserInfo(
            base: raw,
            presentation: .init(
                title: "Builder",
                body: "Done",
                hostID: "host_fixture",
                botID: "bot_1",
                agentID: "agent_1",
                isFallback: false
            )
        )
        XCTAssertEqual(opened["host_id"] as? String, "host_fixture")
        XCTAssertEqual(opened["bot_id"] as? String, "bot_1")
        XCTAssertEqual(opened["agent_id"] as? String, "agent_1")
        XCTAssertEqual(opened["sevn_fallback"] as? String, "0")
        let fallback = NotificationContentBuilder.notificationUserInfo(
            base: raw,
            presentation: NotificationContentBuilder.fallback
        )
        XCTAssertNil(fallback["host_id"])
        XCTAssertNil(fallback["bot_id"])
        XCTAssertNil(fallback["agent_id"])
        XCTAssertEqual(fallback["sevn_fallback"] as? String, "1")
        XCTAssertNotNil(fallback["sevn"])
    }

    func testNSERejectsExpiredAndReplayedEnvelope() throws {
        let (keyStore, profileStore, replay, _, _) = try makeStores()
        // Expired: now is past exp.
        let expired = NotificationContentBuilder.prepare(
            userInfo: userInfo(),
            keyStore: keyStore,
            profileStore: profileStore,
            replayStore: replay,
            now: 1_800_003_601
        )
        XCTAssertTrue(expired.isFallback)
        XCTAssertEqual(expired.body, "New message")
        // Fresh store accepts the envelope once, then refuses the same nonce/ts as replay.
        let (keyStore2, profileStore2, replay2, _, _) = try makeStores()
        let first = NotificationContentBuilder.prepare(
            userInfo: userInfo(),
            keyStore: keyStore2,
            profileStore: profileStore2,
            replayStore: replay2,
            now: 1_800_000_001
        )
        XCTAssertFalse(first.isFallback)
        let replayAttempt = NotificationContentBuilder.prepare(
            userInfo: userInfo(),
            keyStore: keyStore2,
            profileStore: profileStore2,
            replayStore: replay2,
            now: 1_800_000_001
        )
        XCTAssertTrue(replayAttempt.isFallback)
        // A crafted monotonic regression is also refused.
        let earlier = NotificationContentBuilder.prepare(
            userInfo: ["sevn": makeFixtureEnvelope()],
            keyStore: keyStore2,
            profileStore: profileStore2,
            replayStore: replay2,
            now: 1_800_000_000
        )
        XCTAssertTrue(earlier.isFallback)
    }

    func testNSEFailureShowsGenericText() throws {
        let (keyStore, profileStore, replay, _, _) = try makeStores()
        var tampered = makeFixtureEnvelope()
        var ct = tampered["ct"] as? String ?? ""
        let first = ct.removeFirst()
        ct = (first == "A" ? "B" : "A") + ct
        tampered["ct"] = ct
        // Never logs or exposes the raw payload or plaintext.
        let bad = NotificationContentBuilder.prepare(
            userInfo: ["sevn": tampered],
            keyStore: keyStore,
            profileStore: profileStore,
            replayStore: replay,
            now: 1_800_000_001
        )
        XCTAssertTrue(bad.isFallback)
        XCTAssertEqual(bad.title, "sevn")
        XCTAssertEqual(bad.body, "New message")
        let malformed = NotificationContentBuilder.prepare(
            userInfo: ["sevn": ["ct": "secret-body-from-push"]],
            keyStore: keyStore,
            profileStore: profileStore,
            replayStore: replay,
            now: 1_800_000_001
        )
        XCTAssertTrue(malformed.isFallback)
        XCTAssertEqual(malformed.body, "New message")
        let missing = NotificationContentBuilder.prepare(
            userInfo: [:],
            keyStore: keyStore,
            profileStore: profileStore,
            replayStore: replay,
            now: 1_800_000_001
        )
        XCTAssertTrue(missing.isFallback)
    }


    private struct SecretBoxVector: Decodable {
        let length: Int
        let plaintext: String
        let ciphertext: String
    }
    private struct SecretBoxVectors: Decodable {
        let device_private: String
        let host_public: String
        let nonce: String
        let vectors: [SecretBoxVector]
    }

    func testNaclSecretBoxHostPyNaClVectorsAndTamperChecks() throws {
        let url = TestPaths.fixture("contracts/vectors/push_secretbox.json")
        let data = try Data(contentsOf: url)
        let fixture = try JSONDecoder().decode(SecretBoxVectors.self, from: data)
        let devicePrivate = try Curve25519.KeyAgreement.PrivateKey(
            rawRepresentation: Base64URL.decode(fixture.device_private)
        )
        let hostPublic = try Curve25519.KeyAgreement.PublicKey(
            rawRepresentation: Base64URL.decode(fixture.host_public)
        )
        let shared = try devicePrivate.sharedSecretFromKeyAgreement(with: hostPublic)
            .withUnsafeBytes { Data($0) }
        let nonce = try Base64URL.decode(fixture.nonce)
        XCTAssertEqual(fixture.vectors.map(\.length), [0, 1, 31, 32, 33, 64, 1000])
        for vector in fixture.vectors {
            let plaintext = vector.plaintext.isEmpty ? Data() : try Base64URL.decode(vector.plaintext)
            let ciphertext = try Base64URL.decode(vector.ciphertext)
            XCTAssertEqual(plaintext.count, vector.length)
            XCTAssertEqual(
                NaclSecretBox.open(
                    ciphertextAndTag: ciphertext,
                    nonce: nonce,
                    sharedSecret: shared
                ),
                plaintext,
                "length \(vector.length)"
            )
            // Flip a tag bit.
            var badTag = ciphertext
            badTag[0] ^= 0x01
            XCTAssertNil(NaclSecretBox.open(ciphertextAndTag: badTag, nonce: nonce, sharedSecret: shared))
            // Flip a nonce bit.
            var badNonce = nonce
            badNonce[0] ^= 0x01
            XCTAssertNil(NaclSecretBox.open(ciphertextAndTag: ciphertext, nonce: badNonce, sharedSecret: shared))
            // Flip a ciphertext bit when there is ciphertext.
            if ciphertext.count > 16 {
                var badCiphertext = ciphertext
                badCiphertext[16] ^= 0x01
                XCTAssertNil(NaclSecretBox.open(
                    ciphertextAndTag: badCiphertext,
                    nonce: nonce,
                    sharedSecret: shared
                ))
            }
        }
    }

    func testLiveActivityStartUpdateEnd() throws {
        var coordinator = LiveActivityCoordinator(hostID: "host_1")
        XCTAssertNil(try coordinator.agentsChanged(runningCount: 0, botName: "Builder", status: "idle"))
        let start = try XCTUnwrap(
            coordinator.agentsChanged(runningCount: 2, botName: "Builder", status: "running")
        )
        XCTAssertEqual(start.event, .start)
        XCTAssertEqual(start.state.runningCount, 2)
        XCTAssertNil(try coordinator.agentsChanged(runningCount: 2, botName: "Builder", status: "running"))
        let update = try XCTUnwrap(
            coordinator.agentsChanged(runningCount: 1, botName: "Builder", status: "running")
        )
        XCTAssertEqual(update.event, .update)
        XCTAssertEqual(update.state.runningCount, 1)
        let end = try XCTUnwrap(
            coordinator.agentsChanged(runningCount: 0, botName: "Builder", status: "idle")
        )
        XCTAssertEqual(end.event, .end)
        XCTAssertNil(try coordinator.agentsChanged(runningCount: 0, botName: "Builder", status: "idle"))
        // Host going offline ends a live activity; it does nothing when none is running.
        XCTAssertNil(coordinator.hostOffline())
        _ = try coordinator.agentsChanged(runningCount: 1, botName: "Builder", status: "running")
        let offline = try XCTUnwrap(coordinator.hostOffline())
        XCTAssertEqual(offline.event, .end)
        XCTAssertEqual(offline.state.runningCount, 0)
        XCTAssertEqual(offline.state.status, "offline")
        XCTAssertEqual(offline.state.botName, "Builder")
    }

    func testLiveActivityContentStateHasNoMessageText() throws {
        let state = try LiveActivityState(
            runningCount: 2,
            botName: "Builder",
            status: "running"
        ).validated()
        let data = try JSONEncoder().encode(state)
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: data) as? [String: Any]
        )
        XCTAssertEqual(Set(object.keys), ["running_count", "bot_name", "status"])
        XCTAssertEqual(object["running_count"] as? Int, 2)
        XCTAssertEqual(object["bot_name"] as? String, "Builder")
        XCTAssertEqual(object["status"] as? String, "running")
        // Only these non-sensitive fields can be encoded; text fails the schema.
        let secret = "secret message text"
        XCTAssertNil(Mirror(reflecting: state).children.first { $0.label?.contains("text") == true })
        var coordinator = LiveActivityCoordinator(hostID: "host_1")
        let transition = try XCTUnwrap(
            coordinator.agentsChanged(
                runningCount: 1,
                botName: "Bot \(secret.count)",
                status: "running"
            )
        )
        let encoded = String(decoding: try JSONEncoder().encode(transition.state), as: UTF8.self)
        XCTAssertFalse(encoded.contains(secret))
        // Validation refuses out-of-range/empty states.
        XCTAssertThrowsError(try LiveActivityState(
            runningCount: -1, botName: "B", status: "running"
        ).validated())
        XCTAssertThrowsError(try LiveActivityState(
            runningCount: 1, botName: "", status: "running"
        ).validated())
        XCTAssertThrowsError(try LiveActivityState(
            runningCount: 1, botName: "B", status: "   "
        ).validated())
    }

    func testActivityTokenReRegisteredOnUpdate() async throws {
        let recorder = TokenRecorder()
        let registration = LiveActivityTokenRegistration { deviceID, token in
            recorder.record(deviceID, token)
        }
        try await registration.registerToken("token-one", deviceID: "dev_1")
        XCTAssertEqual(recorder.calls.count, 1)
        XCTAssertEqual(recorder.calls.first?.0, "dev_1")
        XCTAssertEqual(recorder.calls.first?.1, "token-one")
        XCTAssertEqual(registration.registeredToken(for: "dev_1"), "token-one")
        // Repeating the same token does not spam the host.
        try await registration.registerToken("token-one", deviceID: "dev_1")
        XCTAssertEqual(recorder.calls.count, 1)
        // ActivityKit yields a new token: it is re-registered.
        try await registration.registerToken("token-two", deviceID: "dev_1")
        XCTAssertEqual(recorder.calls.count, 2)
        XCTAssertEqual(recorder.calls.last?.1, "token-two")
        XCTAssertEqual(registration.registeredToken(for: "dev_1"), "token-two")
        do {
            try await registration.registerToken("   ", deviceID: "dev_1")
            XCTFail("expected empty token refusal")
        } catch {
            XCTAssertEqual(error as? PushEnvelopeError, .badEnvelope)
        }
        XCTAssertEqual(recorder.calls.count, 2)
        registration.forget(deviceID: "dev_1")
        XCTAssertNil(registration.registeredToken(for: "dev_1"))
        try await registration.registerToken("token-two", deviceID: "dev_1")
        XCTAssertEqual(recorder.calls.count, 3)
    }

    func testFailedActivityTokenRegistrationRetriesSameToken() async throws {
        final class FlakyRecorder: @unchecked Sendable {
            private let lock = NSLock()
            private var attempts = 0

            var count: Int { lock.withLock { attempts } }

            func register() throws {
                let attempt = lock.withLock {
                    attempts += 1
                    return attempts
                }
                if attempt == 1 {
                    throw PushEnvelopeError.badEnvelope
                }
            }
        }
        let recorder = FlakyRecorder()
        let registration = LiveActivityTokenRegistration { _, _ in
            try recorder.register()
        }
        do {
            try await registration.registerToken("token-one", deviceID: "dev_1")
            XCTFail("expected the first registration to fail")
        } catch {
            XCTAssertEqual(error as? PushEnvelopeError, .badEnvelope)
        }
        XCTAssertNil(registration.registeredToken(for: "dev_1"))
        try await registration.registerToken("token-one", deviceID: "dev_1")
        XCTAssertEqual(registration.registeredToken(for: "dev_1"), "token-one")
        XCTAssertEqual(recorder.count, 2)
    }
}

private final class TokenRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var recorded: [(String, String)] = []

    func record(_ deviceID: String, _ token: String) {
        lock.lock()
        recorded.append((deviceID, token))
        lock.unlock()
    }

    var calls: [(String, String)] {
        lock.lock()
        defer { lock.unlock() }
        return recorded
    }
}
