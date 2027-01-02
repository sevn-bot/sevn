import CryptoKit
import Foundation
import SevnContracts

public struct PairingHello: Equatable, Sendable {
    public let ticket: String
    public let devicePubkeyEd25519: String
    public let devicePubkeyX25519: String
    public let deviceName: String
    public let platform: String

    public init(
        ticket: String,
        devicePubkeyEd25519: String,
        devicePubkeyX25519: String,
        deviceName: String,
        platform: String
    ) {
        self.ticket = ticket
        self.devicePubkeyEd25519 = devicePubkeyEd25519
        self.devicePubkeyX25519 = devicePubkeyX25519
        self.deviceName = deviceName
        self.platform = platform
    }
}

public struct PairingResult: Equatable, Sendable {
    public let deviceID: String
    public let hostID: String
    public let hostPubkey: String
    public let hostFingerprint: String
    public let scope: DeviceScope
    public let hostPushPubkey: String?

    public init(
        deviceID: String,
        hostID: String,
        hostPubkey: String,
        hostFingerprint: String,
        scope: DeviceScope,
        hostPushPubkey: String?
    ) {
        self.deviceID = deviceID
        self.hostID = hostID
        self.hostPubkey = hostPubkey
        self.hostFingerprint = hostFingerprint
        self.scope = scope
        self.hostPushPubkey = hostPushPubkey
    }
}

public enum DeviceScope: String, Codable, Sendable, CaseIterable {
    case owner
    case member
    case readOnly = "read_only"
}

/// Edge pairing crypto (0080 D2) matching `contracts/vectors/pair_edge.json`.
public enum EdgePairingCrypto {
    public static let lookupLabel = "sevn-v1|pair|lookup|"
    public static let deviceToHostLabel = "sevn-v1|pair|device-to-host|"
    public static let hostToDeviceLabel = "sevn-v1|pair|host-to-device|"
    private static let responsePrefix = "sevn-v1|pair|paired|"
    public static let nonceBytes = 32
    public static let replyNonceBytes = 12

    public struct Session: Sendable {
        public let ticket: String
        public let hostID: String
        public let nonce: Data
        public let pairID: String
        public let hostToDevice: SymmetricKey
    }

    private static func hkdf(_ digest: Data, info: String, length: Int) -> Data {
        let key = SymmetricKey(data: digest)
        let derived = HKDF<SHA256>.deriveKey(
            inputKeyMaterial: key,
            salt: Data(),
            info: Data(info.utf8),
            outputByteCount: length
        )
        return derived.withUnsafeBytes { Data($0) }
    }

    private static func aad(_ label: String, hostID: String, pairID: String) -> Data {
        Data("\(label)\(hostID)|\(pairID)".utf8)
    }

    private static func canonical(_ fields: [String: String]) throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(fields)
    }

    public static func sealHello(
        ticket: String,
        hostID: String,
        fields: [String: String],
        nonce: Data? = nil
    ) throws -> (frame: JSONObject, session: Session) {
        let usedNonce: Data
        if let nonce {
            guard nonce.count == nonceBytes else {
                throw DeviceIdentityError.invalidPairing
            }
            usedNonce = nonce
        } else {
            var bytes = [UInt8](repeating: 0, count: nonceBytes)
            var rng = SystemRandomNumberGenerator()
            for index in bytes.indices { bytes[index] = UInt8.random(in: 0...255, using: &rng) }
            usedNonce = Data(bytes)
        }
        let allowed: Set<String> = [
            "device_pubkey_ed25519", "device_pubkey_x25519", "device_name", "platform",
        ]
        let required: Set<String> = ["device_pubkey_ed25519", "device_name", "platform"]
        let keys = Set(fields.keys)
        guard required.isSubset(of: keys), keys.isSubset(of: allowed) else {
            throw DeviceIdentityError.invalidPairing
        }
        for value in fields.values where value.isEmpty {
            throw DeviceIdentityError.invalidPairing
        }
        guard let ed = fields["device_pubkey_ed25519"], let edRaw = try? Base64URL.decode(ed),
              edRaw.count == 32 else {
            throw DeviceIdentityError.invalidPairing
        }
        if let x = fields["device_pubkey_x25519"] {
            guard let raw = try? Base64URL.decode(x), raw.count == 32 else {
                throw DeviceIdentityError.invalidPairing
            }
        }
        let digest = Data(SHA256.hash(data: Data(ticket.utf8)))
        let pairID = Base64URL.encode(hkdf(digest, info: lookupLabel + hostID, length: 16))
        let deviceKey = SymmetricKey(data: hkdf(digest, info: deviceToHostLabel + hostID, length: 32))
        let hostKey = SymmetricKey(data: hkdf(digest, info: hostToDeviceLabel + hostID, length: 32))
        let gcmNonceData = usedNonce.prefix(12)
        let gcmNonce = try AES.GCM.Nonce(data: gcmNonceData)
        let sealed = try AES.GCM.seal(
            try canonical(fields),
            using: deviceKey,
            nonce: gcmNonce,
            authenticating: aad(deviceToHostLabel, hostID: hostID, pairID: pairID)
        )
        let frame: JSONObject = [
            "t": .string("pair.hello"),
            "pair_id": .string(pairID),
            "nonce": .string(Base64URL.encode(usedNonce)),
            "ct": .string(Base64URL.encode(sealed.ciphertext + sealed.tag)),
        ]
        return (
            frame,
            Session(
                ticket: ticket,
                hostID: hostID,
                nonce: usedNonce,
                pairID: pairID,
                hostToDevice: hostKey
            )
        )
    }

    public static func openResponse(
        frame: JSONObject,
        session: Session,
        expectedHostID: String,
        expectedHostFingerprint: String,
        expectedHostPubkey: String? = nil
    ) throws -> PairingResult {
        guard frame["t"]?.stringValue == "pair.paired",
              let ctText = frame["ct"]?.stringValue,
              let sigText = frame["sig"]?.stringValue else {
            throw DeviceIdentityError.invalidPairing
        }
        let ct: Data
        let sig: Data
        do {
            ct = try Base64URL.decode(ctText)
            sig = try Base64URL.decode(sigText)
        } catch {
            throw DeviceIdentityError.invalidPairing
        }
        guard ct.count >= replyNonceBytes + 16, sig.count == 64 else {
            throw DeviceIdentityError.invalidPairing
        }
        let replyNonceData = ct.prefix(replyNonceBytes)
        let ciphertextAndTag = ct.dropFirst(replyNonceBytes)
        let plain: Data
        do {
            let box = try AES.GCM.SealedBox(combined: replyNonceData + ciphertextAndTag)
            let opened = try AES.GCM.open(
                box,
                using: session.hostToDevice,
                authenticating: aad(
                    hostToDeviceLabel,
                    hostID: session.hostID,
                    pairID: session.pairID
                )
            )
            plain = opened
        } catch {
            throw DeviceIdentityError.invalidPairing
        }
        guard let object = try? JSONDecoder().decode(JSONObject.self, from: plain) else {
            throw DeviceIdentityError.invalidPairing
        }
        guard object["t"]?.stringValue == "paired",
              let deviceID = object["device_id"]?.stringValue, !deviceID.isEmpty,
              let hostID = object["host_id"]?.stringValue, hostID == expectedHostID,
              let hostPubkey = object["host_pubkey"]?.stringValue,
              let scopeText = object["scope"]?.stringValue,
              let scope = DeviceScope(rawValue: scopeText) else {
            throw DeviceIdentityError.invalidPairing
        }
        let hostPubkeyRaw: Data
        do {
            hostPubkeyRaw = try Base64URL.decode(hostPubkey)
        } catch {
            throw DeviceIdentityError.invalidPairing
        }
        guard hostPubkeyRaw.count == 32 else {
            throw DeviceIdentityError.invalidPairing
        }
        let fingerprint = HandshakeVectorLayout.fingerprint(publicKey: hostPubkeyRaw)
        guard fingerprint == expectedHostFingerprint else {
            throw DeviceIdentityError.hostIdentityChanged
        }
        if let expectedHostPubkey, expectedHostPubkey != hostPubkey {
            throw DeviceIdentityError.hostIdentityChanged
        }
        var pushPubkey: String?
        if let rawPush = object["host_push_pubkey"] {
            if rawPush != .null {
                guard let text = rawPush.stringValue, !text.isEmpty,
                      let data = try? Base64URL.decode(text), data.count == 32 else {
                    throw DeviceIdentityError.invalidPairing
                }
                pushPubkey = text
            }
        }
        var message = Data("\(responsePrefix)\(session.hostID)|".utf8)
        message.append(session.nonce)
        message.append(Data([0x7c]))
        message.append(contentsOf: SHA256.hash(data: ct))
        guard let verifyKey = try? Curve25519.Signing.PublicKey(rawRepresentation: hostPubkeyRaw),
              verifyKey.isValidSignature(sig, for: message) else {
            throw DeviceIdentityError.invalidPairing
        }
        return PairingResult(
            deviceID: deviceID,
            hostID: hostID,
            hostPubkey: hostPubkey,
            hostFingerprint: fingerprint,
            scope: scope,
            hostPushPubkey: pushPubkey
        )
    }

    /// Generic verification used when no session was kept (kept for tests and callers).
    public static func validatePairedFields(_ result: PairingResult) throws {
        guard !result.deviceID.isEmpty, !result.hostID.isEmpty,
              let raw = try? Base64URL.decode(result.hostPubkey), raw.count == 32 else {
            throw DeviceIdentityError.invalidPairing
        }
        guard HandshakeVectorLayout.fingerprint(publicKey: raw) == result.hostFingerprint else {
            throw DeviceIdentityError.hostIdentityChanged
        }
    }
}
